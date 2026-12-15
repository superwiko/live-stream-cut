"""Unit and integration tests for M3 Wave 2 offline subtitle ASR engine."""

from __future__ import annotations

import asyncio
import json
import math
import struct
import threading
import time
from collections.abc import Sequence
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.config import AppConfig
from app.core.clock import FakeClock
from app.core.events import EventBus
from app.core.paths import detect_ffmpeg
from app.db.database import DatabaseManager
from app.main import create_app
from app.repositories import clips_repo, params_repo, sessions_repo
from app.services.adapters.sim import SimAdapter
from app.services.media.model_downloader import (
    HF_MIRROR_ENDPOINT,
    HF_OFFICIAL_ENDPOINT,
    QWEN_17B_DIRNAME,
    SILERO_VAD_URLS,
    AsrModelDownloader,
    ModelDownloadCancelledError,
    ProgressCallback,
)
from app.services.media.subtitle_asr import (
    FRAME_BYTES,
    FRAME_MS,
    FRAME_SAMPLES,
    SAMPLE_RATE,
    SILERO_VAD_FILENAME,
    SileroVadRunner,
    SubtitleCue,
    SubtitleJob,
    SubtitleJobResult,
    SubtitleWorker,
    check_asr_environment,
    clean_asr_text,
    extract_audio_16k_pcm,
    format_qwen_system_prompt,
    format_srt_timestamp,
    render_srt,
    render_txt,
    rms_energy_prob,
    segment_pcm_to_spans,
    split_long_cue,
)


def _make_sine_pcm(duration_ms: int, *, freq_hz: float = 440.0, amp: float = 0.4) -> bytes:
    n_samples = int(SAMPLE_RATE * duration_ms / 1000)
    scale = int(32767 * amp)
    samples = [
        int(scale * math.sin(2.0 * math.pi * freq_hz * i / SAMPLE_RATE)) for i in range(n_samples)
    ]
    return struct.pack(f"<{n_samples}h", *samples)


def _make_silence_pcm(duration_ms: int) -> bytes:
    n_samples = int(SAMPLE_RATE * duration_ms / 1000)
    return b"\x00\x00" * n_samples


async def _generate_test_media(output_path: Path, *, duration_sec: float = 1.6) -> Path:
    ffmpeg_bin = detect_ffmpeg()
    assert ffmpeg_bin is not None
    output_path.parent.mkdir(parents=True, exist_ok=True)
    is_flv = output_path.suffix.lower() == ".flv"
    cmd = [
        str(ffmpeg_bin),
        "-hide_banner",
        "-loglevel",
        "error",
        "-nostdin",
        "-f",
        "lavfi",
        "-i",
        f"testsrc2=size=160x120:rate=15:duration={duration_sec:g}",
        "-f",
        "lavfi",
        "-i",
        f"sine=frequency=440:sample_rate=44100:duration={duration_sec:g}",
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-b:a",
        "64k",
    ]
    if is_flv:
        cmd.extend(["-f", "flv"])
    cmd.extend(["-y", str(output_path)])

    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE,
    )
    _, stderr = await asyncio.wait_for(proc.communicate(), timeout=20.0)
    assert proc.returncode == 0, stderr.decode("utf-8", errors="replace")
    assert output_path.is_file() and output_path.stat().st_size > 0
    return output_path


def test_format_srt_timestamp_and_render_outputs() -> None:
    assert format_srt_timestamp(-50) == "00:00:00,000"
    assert format_srt_timestamp(0) == "00:00:00,000"
    assert format_srt_timestamp(1234) == "00:00:01,234"
    assert format_srt_timestamp(3_723_005) == "01:02:03,005"

    assert render_srt([]) == ""
    assert render_txt([]) == ""

    cues = [
        SubtitleCue(index=1, start_ms=500, end_ms=2300, text="欢迎来到今晚的直播间"),
        SubtitleCue(index=2, start_ms=2500, end_ms=4800, text="今天重点体验4K原画高光切片"),
    ]
    srt = render_srt(cues)
    assert srt == (
        "1\n00:00:00,500 --> 00:00:02,300\n欢迎来到今晚的直播间\n\n"
        "2\n00:00:02,500 --> 00:00:04,800\n今天重点体验4K原画高光切片\n"
    )
    assert render_txt(cues) == "欢迎来到今晚的直播间\n今天重点体验4K原画高光切片\n"


def test_clean_asr_text_and_hotword_prompt() -> None:
    assert format_qwen_system_prompt([]) is None
    assert (
        format_qwen_system_prompt(["  ", "4K原画", "4K原画", "Pro Max"])
        == "Vocabulary: 4K原画, Pro Max."
    )
    assert clean_asr_text("Vocabulary: 4K原画, Pro Max.") == ""
    assert clean_asr_text("Vocabulary: 4K原画.\n实际识别出的句子") == "实际识别出的句子"
    assert clean_asr_text("   。。。！！！  ") == ""
    assert clean_asr_text("  全新   Pro Max  开箱啦 ") == "全新 Pro Max 开箱啦"


def test_split_long_cue_by_punctuation_and_balance() -> None:
    # Short cue stays intact
    short = split_long_cue(1000, 3000, "这是一条短字幕", max_chars=28)
    assert short == [(1000, 3000, "这是一条短字幕")]

    # Punctuated long utterance splits neatly along Chinese punctuation
    long_text = (
        "大家好欢迎来到今天的直播间，我们现在重点演示一下4K原画录制和降噪麦克风收音效果，"
        "大家有任何问题都可以直接打在公屏上！"
    )
    parts = split_long_cue(1000, 11000, long_text, max_chars=28)
    assert len(parts) >= 3
    assert parts[0][0] == 1000
    assert parts[-1][1] == 11000
    for idx, (s, e, txt) in enumerate(parts):
        assert len(txt) <= 28
        assert e > s
        if idx > 0:
            assert s >= parts[idx - 1][1]

    # Unpunctuated long string splits into balanced chunks
    unpunct = "高光切片无损录制实时预览降噪麦克风自动字幕导出超级好用真的太强了"
    chunks = split_long_cue(0, 4000, unpunct, max_chars=12)
    assert len(chunks) == 3
    assert all(len(c[2]) <= 12 for c in chunks)
    assert "".join(c[2] for c in chunks) == unpunct


def test_segment_pcm_to_spans_silence_pad_and_long_split() -> None:
    # 1. Two speech bursts separated by a short silence (256 ms = 8 frames) -> pad_ms=160
    #    must clamp midpoint so adjacent spans NEVER overlap; plus a tiny 2-frame spike ignored.
    #    Use silence_ms=220 (7 frames) to trigger cut between burst 1 and burst 2.
    probs_pattern = (
        [0.05] * 4  # 0..128 ms silence
        + [0.90] * 10  # 128..448 ms speech #1 (320 ms >= 250 ms)
        + [0.05] * 8  # 448..704 ms silence (256 ms >= 220 ms)
        + [0.90] * 10  # 704..1024 ms speech #2 (320 ms)
        + [0.05] * 8  # 1024..1280 ms silence
        + [0.90] * 2  # 1280..1344 ms tiny 64ms noise burst (< min_speech_ms)
        + [0.05] * 4
    )
    pcm = b"\x00" * (len(probs_pattern) * FRAME_BYTES)
    idx = 0

    def mock_prob(_frame: bytes) -> float:
        nonlocal idx
        val = probs_pattern[idx]
        idx += 1
        return val

    spans = segment_pcm_to_spans(
        pcm,
        prob_fn=mock_prob,
        silence_ms=220,
        threshold=0.45,
        min_speech_ms=250,
        max_segment_ms=12000,
        pad_ms=160,
    )
    assert len(spans) == 2
    assert spans[0].start_ms == 0  # clamped from 128 - 160
    assert spans[0].end_ms <= spans[1].start_ms  # non-overlapping midpoint clamp
    assert spans[0].end_ms == (448 + 704) // 2
    assert spans[1].start_ms == (448 + 704) // 2

    # 2. Long continuous speech exceeding max_segment_ms splits at low-probability dip
    long_probs = [0.92] * 40 + [0.46, 0.45, 0.46] + [0.92] * 40  # 83 frames = 2656 ms
    long_pcm = b"\x00" * (len(long_probs) * FRAME_BYTES)
    idx2 = 0

    def mock_long_prob(_frame: bytes) -> float:
        nonlocal idx2
        val = long_probs[idx2]
        idx2 += 1
        return val

    long_spans = segment_pcm_to_spans(
        long_pcm,
        prob_fn=mock_long_prob,
        silence_ms=550,
        threshold=0.45,
        min_speech_ms=250,
        max_segment_ms=1600,  # 50 frames
        pad_ms=160,
    )
    assert len(long_spans) == 2
    # Dip is at frames 40..42 (1280..1344 ms); split must land right in that dip
    assert 1248 <= long_spans[0].end_ms <= 1376
    assert long_spans[0].end_ms == long_spans[1].start_ms

    # 3. Pure RMS fallback (prob_fn=None) detects loud sine burst surrounded by silence
    rms_pcm = _make_silence_pcm(400) + _make_sine_pcm(600, amp=0.5) + _make_silence_pcm(700)
    rms_spans = segment_pcm_to_spans(rms_pcm, prob_fn=None, silence_ms=400, min_speech_ms=250)
    assert len(rms_spans) == 1
    assert rms_spans[0].start_ms <= 400
    assert rms_spans[0].end_ms >= 950


def test_silero_vad_runner_readonly_if_present() -> None:
    vad_path = params_repo.default_asr_models_dir() / "silero_vad.onnx"
    if not vad_path.is_file():
        pytest.skip("silero_vad.onnx not present in default local models dir")

    runner = SileroVadRunner(vad_path)
    assert runner.available() is True
    try:
        silence_frame = b"\x00\x00" * FRAME_SAMPLES
        sine_frame = _make_sine_pcm(FRAME_MS, freq_hz=440.0, amp=0.4)[:FRAME_BYTES]
        p_sil = runner(silence_frame)
        p_sine = runner(sine_frame)
        assert 0.0 <= p_sil <= 1.0
        assert 0.0 <= p_sine <= 1.0
        assert p_sil < 0.3
    finally:
        runner.close()


async def test_subtitle_worker_serial_atomic_and_idle_unload(tmp_path: Path) -> None:
    media1 = await _generate_test_media(tmp_path / "clip1.mp4", duration_sec=1.0)
    media2 = await _generate_test_media(tmp_path / "clip2.mp4", duration_sec=1.0)

    # Also test multi-file audio extraction directly
    pcm_concat = await extract_audio_16k_pcm([media1, media2])
    assert len(pcm_concat) > SAMPLE_RATE * 2  # > 1 second of 16k s16le PCM

    active_now = 0
    max_active = 0
    unloaded = asyncio.Event()

    class SpyTranscriber:
        def __init__(self) -> None:
            self._loaded = False
            self.calls: list[tuple[int, tuple[str, ...]]] = []
            self.unload_calls = 0

        @property
        def is_loaded(self) -> bool:
            return self._loaded

        def transcribe_pcm(self, pcm: bytes, hotwords: Sequence[str] = ()) -> str:
            nonlocal active_now, max_active
            self._loaded = True
            active_now += 1
            max_active = max(max_active, active_now)
            try:
                time.sleep(0.05)
                self.calls.append((len(pcm), tuple(hotwords)))
                return f"测试字幕段{len(self.calls)}，热词{hotwords[0] if hotwords else '无'}"
            finally:
                active_now -= 1

        def unload(self) -> None:
            if self._loaded:
                self._loaded = False
                self.unload_calls += 1
                unloaded.set()

    spy = SpyTranscriber()
    events: list[SubtitleJobResult] = []

    async def on_update(res: SubtitleJobResult) -> None:
        events.append(res)

    worker = SubtitleWorker(
        on_update=on_update,
        unload_idle_sec=0.15,
        transcriber=spy,
        vad_prob_fn=rms_energy_prob,
    )
    try:
        out_dir = tmp_path / "out"
        job1 = SubtitleJob(
            target_kind="clip",
            target_id="clp_1",
            session_id="ses_1",
            media_paths=(media1,),
            output_dir=out_dir,
            output_stem="001_first",
            models_dir=tmp_path / "models",
            model_name="Qwen3-ASR-1.7B-6bit",
            hotwords=("高光切片",),
        )
        job2 = SubtitleJob(
            target_kind="clip",
            target_id="clp_2",
            session_id="ses_1",
            media_paths=(media2,),
            output_dir=out_dir,
            output_stem="002_second",
            models_dir=tmp_path / "models",
            model_name="Qwen3-ASR-1.7B-6bit",
            hotwords=("高光切片",),
        )
        assert worker.enqueue(job1) is True
        assert worker.enqueue(job1) is False  # duplicate deduplicated
        assert worker.enqueue(job2) is True

        await worker.wait_idle(timeout_sec=10.0)
        assert max_active == 1  # strictly serial
        assert len(spy.calls) == 2

        # Verify atomic 3-file bundle
        for stem in ("001_first", "002_second"):
            srt_p = out_dir / f"{stem}.srt"
            txt_p = out_dir / f"{stem}.txt"
            json_p = out_dir / f"{stem}.transcript.json"
            assert srt_p.is_file()
            assert txt_p.is_file()
            assert json_p.is_file()
            data = json.loads(json_p.read_text(encoding="utf-8"))
            assert data["version"] == 1
            assert data["model"] == "Qwen3-ASR-1.7B-6bit"
            assert data["language"] == "Chinese"
            assert data["hotwords"] == ["高光切片"]
            assert data["duration_ms"] > 500
            assert len(data["segments"]) >= 1
            assert "高光切片" in srt_p.read_text(encoding="utf-8")

        # Verify idle auto-unload fires automatically after unload_idle_sec
        await asyncio.wait_for(unloaded.wait(), timeout=2.0)
        assert spy.unload_calls >= 1
        assert worker.is_model_loaded is False
        assert worker.unload_count >= 1
    finally:
        await worker.shutdown()


def test_asr_settings_self_check_and_model_dir_detection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.api import routes_settings

    monkeypatch.setattr(routes_settings, "disk_free_gb", lambda _path: 50.0)
    # Local <data_root>/models/Qwen3-ASR-1.7B-6bit takes top priority when present
    local_model = tmp_path / "models" / "Qwen3-ASR-1.7B-6bit"
    local_model.mkdir(parents=True, exist_ok=True)
    (local_model / "config.json").write_text("{}", encoding="utf-8")
    (local_model / "model.safetensors").write_bytes(b"fake")

    detected = params_repo.default_asr_models_dir(tmp_path)
    assert detected == (tmp_path / "models").resolve()

    # Empty dir fails asr check, but MUST NOT turn overall_ok red
    empty_models = tmp_path / "empty_models"
    empty_models.mkdir()
    check_bad = check_asr_environment(empty_models, "Qwen3-ASR-1.7B-6bit")
    assert check_bad.ok is False

    cfg = AppConfig(mode="sim", data_root=tmp_path)
    app = create_app(config=cfg)
    with TestClient(app) as client:
        # Default hotwords must be empty and brand-neutral
        assert params_repo.DEFAULT_ASR_HOTWORDS == ()
        assert params_repo.DEFAULT_PARAMS["asr_hotwords"] == []
        initial = client.get("/api/settings").json()
        assert initial["asr_model_name"] == "Qwen3-ASR-1.7B-6bit"
        assert initial["asr_hotwords"] == []

        put_resp = client.put(
            "/api/settings",
            json={
                "asr_models_dir": str(empty_models),
                "asr_model_name": "Qwen3-ASR-0.6B-8bit",
                "asr_hotwords": ["4K原画", "Pro Max", "4K原画"],
                "asr_auto_transcribe": True,
            },
        )
        assert put_resp.status_code == 200
        body = put_resp.json()
        assert body["asr_models_dir"] == str(empty_models.resolve())
        # Model is locked to the sole high-accuracy 1.7B weights
        assert body["asr_model_name"] == "Qwen3-ASR-1.7B-6bit"
        assert body["asr_hotwords"] == ["4K原画", "Pro Max"]
        assert body["asr_auto_transcribe"] is True

        sc = client.get("/api/settings/self-check")
        assert sc.status_code == 200
        sc_data = sc.json()
        assert sc_data["asr"]["ok"] is False
        assert sc_data["ok"] is True  # ASR unavailability does NOT break overall_ok

        # Reject > 150 hotwords
        too_many = client.put(
            "/api/settings",
            json={"asr_hotwords": [f"热词{i}" for i in range(151)]},
        )
        assert too_many.status_code == 422

        # Hotword echo hallucination guard
        hw = ["直播间", "高光切片", "降噪麦克风", "Pro Max"]
        assert clean_asr_text("直播间，高光切片，降噪麦克风，Pro Max", hw) == ""
        assert clean_asr_text("今天给大家演示直播间高光切片和降噪麦克风的效果", hw) != ""


async def test_integration_clip_session_subtitles_delete_and_auto(tmp_path: Path) -> None:
    clock = FakeClock()
    db = DatabaseManager(data_root=tmp_path, clock=clock)
    conn = await db.connect()
    await db.migrate()

    # Seed one completed session with raw/part_001.flv and one ready clip (NO master MP4)
    ses = await sessions_repo.create_session(
        conn,
        room_id="sim:test",
        room_ref="sim:test",
        room_title="字幕集成测试间",
        dir_rel_path="2026-12-14_sub_test",
        base_dir=str((tmp_path / "recordings").resolve()),
        orientation="landscape",
        width=160,
        height=120,
        coded_width=160,
        coded_height=120,
        fps=15.0,
        video_codec="h264",
        audio_codec="aac",
        quality_label="SIM",
        status="stopped",
        clock=clock,
    )
    session_dir = tmp_path / "recordings" / "2026-12-14_sub_test"
    raw_flv = await _generate_test_media(session_dir / "raw" / "part_001.flv", duration_sec=1.5)
    clip_mp4 = await _generate_test_media(
        session_dir / "clips" / "001_000000-000001.mp4", duration_sec=1.2
    )
    await sessions_repo.create_raw_part(
        conn,
        session_id=ses["id"],
        part_index=1,
        file_name=raw_flv.name,
        logical_start_ms=0,
        clock=clock,
    )
    await sessions_repo.update_raw_part(
        conn,
        (await sessions_repo.list_raw_parts(conn, ses["id"]))[0]["id"],
        logical_end_ms=1500,
        duration_ms=1500,
        size_bytes=raw_flv.stat().st_size,
        keyframes_ms=[0],
    )
    clip = await clips_repo.create_clip(
        conn,
        session_id=ses["id"],
        seq_no=1,
        start_ms=0,
        end_ms=1200,
        file_name=clip_mp4.name,
        status="ready",
        clock=clock,
    )
    await db.close()

    def fake_transcribe(_pcm: bytes, hotwords: Sequence[str]) -> str:
        hw = ",".join(hotwords) if hotwords else "默认"
        return f"你好这里是高清直播间，热词是{hw}。"

    cfg = AppConfig(mode="sim", data_root=tmp_path)
    app = create_app(
        config=cfg,
        clock=clock,
        subtitle_transcribe_fn=fake_transcribe,
        subtitle_vad_prob_fn=rms_energy_prob,
        subtitle_unload_idle_sec=0.5,
    )

    with TestClient(app) as client:
        # Configure hotwords
        client.put("/api/settings", json={"asr_hotwords": ["4K原画"]})

        # 1. Clip subtitle full pipeline: POST -> WS event + GET -> download srt/txt/json
        with client.websocket_connect("/ws/console") as ws:
            init_msg = ws.receive_json()
            assert init_msg["type"] == "init_snapshot"

            post_clip = client.post(f"/api/clips/{clip['id']}/subtitles")
            assert post_clip.status_code == 200
            assert post_clip.json()["subtitle_status"] == "queued"

            sub_statuses: list[str] = []
            for _ in range(30):
                ev = ws.receive_json()
                if ev["type"] == "subtitle_updated" and ev["data"]["target_id"] == clip["id"]:
                    sub_statuses.append(ev["data"]["subtitle_status"])
                    if ev["data"]["subtitle_status"] == "ready":
                        break
            assert "queued" in sub_statuses
            assert "ready" in sub_statuses

        resp = client.get(f"/api/clips/{clip['id']}/subtitles")
        assert resp.status_code == 200
        clip_sub = resp.json()
        assert clip_sub["subtitle_status"] == "ready"
        assert clip_sub["target_kind"] == "clip"
        assert clip_sub["subtitle_srt_name"] == "001_000000-000001.srt"
        assert clip_sub["subtitle_txt_name"] == "001_000000-000001.txt"
        assert clip_sub["subtitle_json_name"] == "001_000000-000001.transcript.json"
        assert clip_sub["hotwords"] == ["4K原画"]
        assert len(clip_sub["segments"]) >= 1
        assert "4K原画" in clip_sub["segments"][0]["text"]

        for fmt, expected_substr in (
            ("srt", "-->"),
            ("txt", "你好这里是高清直播间"),
            ("json", '"version": 1'),
        ):
            dl = client.get(f"/api/clips/{clip['id']}/subtitles/download?format={fmt}")
            assert dl.status_code == 200
            assert expected_substr in dl.text

        # 2. Session master subtitle directly from raw/part_001.flv (no master MP4 exported)
        post_ses = client.post(f"/api/sessions/{ses['id']}/subtitles")
        assert post_ses.status_code == 200
        assert post_ses.json()["master_subtitle_status"] == "queued"

        ses_sub = None
        for _ in range(100):
            resp = client.get(f"/api/sessions/{ses['id']}/subtitles")
            assert resp.status_code == 200
            data = resp.json()
            if data["subtitle_status"] == "ready":
                ses_sub = data
                break
            time.sleep(0.05)
        assert ses_sub is not None
        assert ses_sub["target_kind"] == "session"
        assert ses_sub["subtitle_srt_name"] == "master_subtitles.srt"
        assert ses_sub["subtitle_txt_name"] == "master_subtitles.txt"
        assert ses_sub["subtitle_json_name"] == "master_subtitles.transcript.json"
        assert len(ses_sub["segments"]) >= 1

        dl_ses_srt = client.get(f"/api/sessions/{ses['id']}/subtitles/download?format=srt")
        assert dl_ses_srt.status_code == 200
        assert "-->" in dl_ses_srt.text

        # 3. DELETE /api/clips/{id} must remove .srt / .txt / .transcript.json along with .mp4
        srt_file = session_dir / "clips" / "001_000000-000001.srt"
        txt_file = session_dir / "clips" / "001_000000-000001.txt"
        json_file = session_dir / "clips" / "001_000000-000001.transcript.json"
        assert srt_file.is_file() and txt_file.is_file() and json_file.is_file()

        del_resp = client.delete(f"/api/clips/{clip['id']}")
        assert del_resp.status_code == 200
        assert not clip_mp4.exists()
        assert not srt_file.exists()
        assert not txt_file.exists()
        assert not json_file.exists()


def test_auto_transcribe_triggers_on_clip_export_ready(tmp_path: Path) -> None:
    def fake_transcribe(_pcm: bytes, _hotwords: Sequence[str]) -> str:
        return "自动字幕识别成功"

    cfg = AppConfig(mode="sim", data_root=tmp_path)
    app = create_app(
        config=cfg,
        adapter_factory=lambda _ref: SimAdapter(size_override=(160, 120), fps_override=15.0),
        subtitle_transcribe_fn=fake_transcribe,
        subtitle_vad_prob_fn=rms_energy_prob,
        subtitle_unload_idle_sec=0.5,
    )

    with TestClient(app) as client:
        assert (
            client.put(
                "/api/settings",
                json={"asr_auto_transcribe": True, "min_clip_sec": 0.5},
            ).status_code
            == 200
        )

        conn_resp = client.post("/api/session/connect", json={"room_ref": "sim:landscape"})
        assert conn_resp.status_code == 200
        rec = client.post("/api/session/record/start")
        assert rec.status_code == 200

        # Wait ~1.5s for media frames to flush into master writer
        time.sleep(1.5)
        cut = client.post("/api/session/cut")
        assert cut.status_code == 200
        clip_id = cut.json()["id"]

        # Wait for both clip export and auto-triggered subtitle transcription to reach ready
        sub_ready = None
        for _ in range(160):
            r = client.get(f"/api/clips/{clip_id}/subtitles")
            if r.status_code == 200 and r.json()["subtitle_status"] == "ready":
                sub_ready = r.json()
                break
            time.sleep(0.05)

        assert sub_ready is not None
        assert len(sub_ready["segments"]) >= 1
        assert sub_ready["segments"][0]["text"] == "自动字幕识别成功"

        client.post("/api/session/disconnect")


async def test_crash_recovery_marks_pending_subtitles_failed(tmp_path: Path) -> None:
    clock = FakeClock()
    db = DatabaseManager(data_root=tmp_path, clock=clock)
    conn = await db.connect()
    await db.migrate()

    ses1 = await sessions_repo.create_session(
        conn,
        room_id="r1",
        room_ref="r1",
        room_title="恢复测试1",
        dir_rel_path="ses1",
        orientation="portrait",
        width=1080,
        height=1920,
        coded_width=1080,
        coded_height=1920,
        status="stopped",
        clock=clock,
    )
    ses2 = await sessions_repo.create_session(
        conn,
        room_id="r2",
        room_ref="r2",
        room_title="恢复测试2",
        dir_rel_path="ses2",
        orientation="portrait",
        width=1080,
        height=1920,
        coded_width=1080,
        coded_height=1920,
        status="stopped",
        clock=clock,
    )
    await sessions_repo.update_session(conn, ses1["id"], master_subtitle_status="running")
    await sessions_repo.update_session(conn, ses2["id"], master_subtitle_status="queued")

    clp1 = await clips_repo.create_clip(
        conn,
        session_id=ses1["id"],
        seq_no=1,
        start_ms=0,
        end_ms=2000,
        file_name="001.mp4",
        status="ready",
        clock=clock,
    )
    clp2 = await clips_repo.create_clip(
        conn,
        session_id=ses1["id"],
        seq_no=2,
        start_ms=2000,
        end_ms=4000,
        file_name="002.mp4",
        status="ready",
        clock=clock,
    )
    await clips_repo.update_clip(conn, clp1["id"], subtitle_status="running")
    await clips_repo.update_clip(conn, clp2["id"], subtitle_status="queued")
    await db.close()

    cfg = AppConfig(mode="sim", data_root=tmp_path)
    app = create_app(config=cfg, clock=clock)
    with TestClient(app) as client:
        s1 = client.get(f"/api/sessions/{ses1['id']}").json()
        s2 = client.get(f"/api/sessions/{ses2['id']}").json()
        assert s1["master_subtitle_status"] == "failed"
        assert "LiveCut 上次意外退出，这项任务没有完成，请点击重试" in (
            s1["master_subtitle_error"] or ""
        )
        assert s2["master_subtitle_status"] == "failed"
        assert "LiveCut 上次意外退出，这项任务没有完成，请点击重试" in (
            s2["master_subtitle_error"] or ""
        )

        clips_by_id = {c["id"]: c for c in s1["clips"]}
        assert clips_by_id[clp1["id"]]["subtitle_status"] == "failed"
        assert "LiveCut 上次意外退出，这项任务没有完成，请点击重试" in (
            clips_by_id[clp1["id"]]["subtitle_error"] or ""
        )
        assert clips_by_id[clp2["id"]]["subtitle_status"] == "failed"
        assert "LiveCut 上次意外退出，这项任务没有完成，请点击重试" in (
            clips_by_id[clp2["id"]]["subtitle_error"] or ""
        )


def test_pick_directory_empty_and_optional_body(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured_scripts: list[str] = []

    class _FakeProc:
        returncode = 0

        async def communicate(self) -> tuple[bytes, bytes]:
            return f"{tmp_path}\n".encode(), b""

    async def _fake_exec(*args: object, **_kwargs: object) -> _FakeProc:
        captured_scripts.append(str(args[-1]))
        return _FakeProc()

    monkeypatch.setattr("platform.system", lambda: "Darwin")
    monkeypatch.setattr("asyncio.create_subprocess_exec", _fake_exec)

    cfg = AppConfig(mode="sim", data_root=tmp_path)
    app = create_app(config=cfg)
    with TestClient(app) as client:
        # 1. Empty body remains 100% backward compatible
        r1 = client.post("/api/settings/pick-directory")
        assert r1.status_code == 200
        assert r1.json() == {"path": str(tmp_path.resolve()), "cancelled": False}
        assert "选择录像保存根目录" in captured_scripts[0]

        # 2. Optional JSON body overrides prompt and default_path
        custom_dir = tmp_path / "models_dir"
        custom_dir.mkdir()
        r2 = client.post(
            "/api/settings/pick-directory",
            json={"prompt": "选择本地 ASR 模型目录", "default_path": str(custom_dir)},
        )
        assert r2.status_code == 200
        assert r2.json() == {"path": str(tmp_path.resolve()), "cancelled": False}
        assert "选择本地 ASR 模型目录" in captured_scripts[1]
        assert str(custom_dir.resolve()) in captured_scripts[1]


async def test_missing_local_model_returns_409_before_enqueueing(tmp_path: Path) -> None:
    clock = FakeClock()
    db = DatabaseManager(data_root=tmp_path, clock=clock)
    conn = await db.connect()
    await db.migrate()

    ses = await sessions_repo.create_session(
        conn,
        room_id="sim:nomodel",
        room_ref="sim:nomodel",
        room_title="缺模型409测试间",
        dir_rel_path="2026-12-14_no_model",
        base_dir=str((tmp_path / "recordings").resolve()),
        orientation="landscape",
        width=160,
        height=120,
        coded_width=160,
        coded_height=120,
        fps=15.0,
        video_codec="h264",
        audio_codec="aac",
        quality_label="SIM",
        status="stopped",
        clock=clock,
    )
    session_dir = tmp_path / "recordings" / "2026-12-14_no_model"
    raw_flv = await _generate_test_media(session_dir / "raw" / "part_001.flv", duration_sec=0.8)
    clip_mp4 = await _generate_test_media(
        session_dir / "clips" / "001_000000-000001.mp4", duration_sec=0.8
    )
    await sessions_repo.create_raw_part(
        conn,
        session_id=ses["id"],
        part_index=1,
        file_name=raw_flv.name,
        logical_start_ms=0,
        clock=clock,
    )
    clip = await clips_repo.create_clip(
        conn,
        session_id=ses["id"],
        seq_no=1,
        start_ms=0,
        end_ms=800,
        file_name=clip_mp4.name,
        status="ready",
        clock=clock,
    )
    await db.close()

    empty_models = tmp_path / "empty_asr_models"
    empty_models.mkdir()

    cfg = AppConfig(mode="sim", data_root=tmp_path)
    app = create_app(config=cfg, clock=clock)
    with TestClient(app) as client:
        assert (
            client.put("/api/settings", json={"asr_models_dir": str(empty_models)}).status_code
            == 200
        )

        expected_msg = "自动字幕组件尚未下载，可在「设置 → 自动字幕」一键下载"

        clip_resp = client.post(f"/api/clips/{clip['id']}/subtitles")
        assert clip_resp.status_code == 409
        assert clip_resp.json()["detail"] == expected_msg
        assert client.get(f"/api/clips/{clip['id']}/subtitles").json()["subtitle_status"] == "idle"

        ses_resp = client.post(f"/api/sessions/{ses['id']}/subtitles")
        assert ses_resp.status_code == 409
        assert ses_resp.json()["detail"] == expected_msg
        assert (
            client.get(f"/api/sessions/{ses['id']}/subtitles").json()["subtitle_status"] == "idle"
        )


async def test_model_downloader_unit_progress_idempotent_fallback_and_cancel(
    tmp_path: Path,
) -> None:
    # 1. Mirror fallback + VAD fallback + progress events + idempotency
    models_dir = tmp_path / "models_fallback"
    events = EventBus(clock=FakeClock())
    vad_attempts: list[str] = []
    qwen_attempts: list[str] = []

    async def fake_vad(
        url: str,
        target_path: Path,
        on_progress: ProgressCallback,
        cancel_event: threading.Event,
    ) -> None:
        vad_attempts.append(url)
        if url == SILERO_VAD_URLS[0]:
            raise RuntimeError("primary vad timeout")
        on_progress(512, 1024)
        await asyncio.sleep(0.03)
        if cancel_event.is_set():
            raise ModelDownloadCancelledError("cancelled")
        target_path.parent.mkdir(parents=True, exist_ok=True)
        target_path.write_bytes(b"vad" * 256)
        on_progress(1024, 1024)

    def fake_qwen(
        _repo_id: str,
        local_dir: Path,
        endpoint: str,
        cancel_event: threading.Event,
    ) -> None:
        qwen_attempts.append(endpoint)
        if endpoint == HF_MIRROR_ENDPOINT:
            raise RuntimeError("mirror 502")
        local_dir.mkdir(parents=True, exist_ok=True)
        (local_dir / "config.json").write_text('{"model_type": "qwen3_asr"}', encoding="utf-8")
        # Write weights in two steps so directory scanner emits progress while downloading
        (local_dir / "part.tmp").write_bytes(b"\x01" * 2048)
        time.sleep(0.06)
        if cancel_event.is_set():
            raise ModelDownloadCancelledError("cancelled")
        (local_dir / "model.safetensors").write_bytes(b"\x02" * 4096)
        (local_dir / "part.tmp").unlink()

    downloader = AsrModelDownloader(
        events=events,
        download_vad_fn=fake_vad,
        download_qwen_fn=fake_qwen,
        mlx_installed_fn=lambda: True,
        progress_poll_interval_sec=0.02,
        estimated_qwen_bytes=8192,
    )

    init_status = downloader.get_status(models_dir)
    assert init_status.qwen_ready is False
    assert init_status.vad_ready is False
    assert init_status.ready is False
    assert init_status.download_state == "idle"
    assert init_status.model_name == QWEN_17B_DIRNAME

    received: list[dict[str, object]] = []
    async with events.subscribe(maxsize=256) as queue:
        started = await downloader.start_download(models_dir, use_mirror=True)
        assert started.download_state == "downloading"
        # Idempotent while downloading
        again_downloading = await downloader.start_download(models_dir, use_mirror=True)
        assert again_downloading.download_state == "downloading"

        await downloader.wait_idle(timeout_sec=5.0)
        while not queue.empty():
            frame = queue.get_nowait()
            if frame.type == "model_download_updated":
                received.append(frame.data)

    assert vad_attempts == list(SILERO_VAD_URLS)
    assert qwen_attempts == [HF_MIRROR_ENDPOINT, HF_OFFICIAL_ENDPOINT]
    assert any(ev["stage"] == "downloading_vad" for ev in received)
    assert any(ev["stage"] == "downloading_qwen" for ev in received)
    assert received[-1]["download_state"] == "ready"
    assert received[-1]["percent"] == 100.0
    assert received[-1]["ready"] is True

    final_status = downloader.get_status(models_dir)
    assert final_status.qwen_ready is True
    assert final_status.vad_ready is True
    assert final_status.ready is True
    assert final_status.download_state == "ready"
    assert final_status.percent == 100.0

    # Calling start_download again when ready is idempotent and performs no downloads
    prev_vad_calls = len(vad_attempts)
    prev_qwen_calls = len(qwen_attempts)
    idempotent = await downloader.start_download(models_dir, use_mirror=True)
    assert idempotent.download_state == "ready"
    assert idempotent.ready is True
    assert len(vad_attempts) == prev_vad_calls
    assert len(qwen_attempts) == prev_qwen_calls

    # 2. Reverse fallback (use_mirror=False: official -> mirror) + all-fail error reporting
    fail_dir = tmp_path / "models_fail"
    fail_endpoints: list[str] = []

    async def ok_vad(
        _url: str,
        target_path: Path,
        on_progress: ProgressCallback,
        _cancel_event: threading.Event,
    ) -> None:
        target_path.parent.mkdir(parents=True, exist_ok=True)
        target_path.write_bytes(b"ok_vad")
        on_progress(6, 6)

    def always_fail_qwen(
        _repo_id: str,
        _local_dir: Path,
        endpoint: str,
        _cancel_event: threading.Event,
    ) -> None:
        fail_endpoints.append(endpoint)
        raise RuntimeError(f"network error from {endpoint}")

    fail_dl = AsrModelDownloader(
        events=events,
        download_vad_fn=ok_vad,
        download_qwen_fn=always_fail_qwen,
        mlx_installed_fn=lambda: True,
        progress_poll_interval_sec=0.02,
    )
    await fail_dl.start_download(fail_dir, use_mirror=False)
    await fail_dl.wait_idle(timeout_sec=5.0)
    assert fail_endpoints == [HF_OFFICIAL_ENDPOINT, HF_MIRROR_ENDPOINT]
    failed_status = fail_dl.get_status(fail_dir)
    assert failed_status.download_state == "failed"
    assert failed_status.ready is False
    assert failed_status.error is not None
    assert "自动字幕组件下载失败" in failed_status.error

    # 3. Cancel in-flight download
    cancel_dir = tmp_path / "models_cancel"
    started_evt = asyncio.Event()

    async def slow_vad(
        _url: str,
        _target_path: Path,
        _on_progress: ProgressCallback,
        cancel_event: threading.Event,
    ) -> None:
        started_evt.set()
        for _ in range(100):
            if cancel_event.is_set():
                raise ModelDownloadCancelledError("cancelled")
            await asyncio.sleep(0.02)

    cancel_dl = AsrModelDownloader(
        events=events,
        download_vad_fn=slow_vad,
        download_qwen_fn=always_fail_qwen,
        mlx_installed_fn=lambda: True,
        progress_poll_interval_sec=0.02,
    )
    await cancel_dl.start_download(cancel_dir, use_mirror=True)
    await asyncio.wait_for(started_evt.wait(), timeout=2.0)
    cancelled = await cancel_dl.cancel_download(cancel_dir)
    assert cancelled.download_state == "cancelled"
    assert cancelled.ready is False
    assert cancel_dl.is_downloading is False


def test_asr_models_rest_and_ws_lifecycle(tmp_path: Path) -> None:
    models_dir = tmp_path / "rest_models"
    models_dir.mkdir()

    async def fake_vad(
        _url: str,
        target_path: Path,
        on_progress: ProgressCallback,
        cancel_event: threading.Event,
    ) -> None:
        on_progress(256, 512)
        await asyncio.sleep(0.03)
        if cancel_event.is_set():
            raise ModelDownloadCancelledError("cancelled")
        target_path.parent.mkdir(parents=True, exist_ok=True)
        target_path.write_bytes(b"v" * 512)
        on_progress(512, 512)

    def fake_qwen(
        _repo_id: str,
        local_dir: Path,
        _endpoint: str,
        cancel_event: threading.Event,
    ) -> None:
        local_dir.mkdir(parents=True, exist_ok=True)
        (local_dir / "config.json").write_text("{}", encoding="utf-8")
        time.sleep(0.05)
        if cancel_event.is_set():
            raise ModelDownloadCancelledError("cancelled")
        (local_dir / "model.safetensors").write_bytes(b"q" * 2048)

    downloader = AsrModelDownloader(
        download_vad_fn=fake_vad,
        download_qwen_fn=fake_qwen,
        mlx_installed_fn=lambda: True,
        progress_poll_interval_sec=0.02,
        estimated_qwen_bytes=4096,
    )
    cfg = AppConfig(mode="sim", data_root=tmp_path)
    app = create_app(config=cfg, model_downloader=downloader)

    with TestClient(app) as client:
        assert (
            client.put("/api/settings", json={"asr_models_dir": str(models_dir)}).status_code
            == 200
        )

        # Initial status: idle & not ready
        s0 = client.get("/api/settings/asr-models/status")
        assert s0.status_code == 200
        d0 = s0.json()
        assert d0["models_dir"] == str(models_dir.resolve())
        assert d0["model_name"] == QWEN_17B_DIRNAME
        assert d0["qwen_ready"] is False
        assert d0["vad_ready"] is False
        assert d0["ready"] is False
        assert d0["download_state"] == "idle"
        assert d0["estimated_size_gb"] == 1.9

        # Trigger download & verify /ws/console receives model_download_updated events until ready
        with client.websocket_connect("/ws/console") as ws:
            assert ws.receive_json()["type"] == "init_snapshot"

            dl_resp = client.post("/api/settings/asr-models/download", json={"use_mirror": True})
            assert dl_resp.status_code == 200
            assert dl_resp.json()["download_state"] == "downloading"

            seen_states: list[str] = []
            for _ in range(40):
                ev = ws.receive_json()
                if ev["type"] == "model_download_updated":
                    seen_states.append(str(ev["data"]["download_state"]))
                    if ev["data"]["download_state"] == "ready":
                        assert ev["data"]["percent"] == 100.0
                        assert ev["data"]["ready"] is True
                        break
            assert "downloading" in seen_states
            assert "ready" in seen_states

        s1 = client.get("/api/settings/asr-models/status").json()
        assert s1["ready"] is True
        assert s1["qwen_ready"] is True
        assert s1["vad_ready"] is True
        assert s1["download_state"] == "ready"
        assert s1["percent"] == 100.0

        # Idempotent second POST when already ready (including empty body default use_mirror=True)
        dl_again = client.post("/api/settings/asr-models/download")
        assert dl_again.status_code == 200
        assert dl_again.json()["download_state"] == "ready"
        assert dl_again.json()["ready"] is True

    # Test REST cancel endpoint on a fresh blocking downloader
    cancel_models_dir = tmp_path / "rest_cancel_models"
    cancel_models_dir.mkdir()
    vad_entered = threading.Event()

    async def blocking_vad(
        _url: str,
        _target_path: Path,
        _on_progress: ProgressCallback,
        cancel_event: threading.Event,
    ) -> None:
        vad_entered.set()
        while not cancel_event.is_set():
            await asyncio.sleep(0.02)
        raise ModelDownloadCancelledError("cancelled")

    cancel_downloader = AsrModelDownloader(
        download_vad_fn=blocking_vad,
        download_qwen_fn=fake_qwen,
        mlx_installed_fn=lambda: True,
        progress_poll_interval_sec=0.02,
    )
    app2 = create_app(
        config=AppConfig(mode="sim", data_root=tmp_path),
        model_downloader=cancel_downloader,
    )
    with TestClient(app2) as client2:
        assert (
            client2.put(
                "/api/settings", json={"asr_models_dir": str(cancel_models_dir)}
            ).status_code
            == 200
        )
        start_r = client2.post("/api/settings/asr-models/download", json={"use_mirror": False})
        assert start_r.status_code == 200
        assert start_r.json()["download_state"] == "downloading"
        assert vad_entered.wait(timeout=2.0)

        cancel_r = client2.post("/api/settings/asr-models/cancel")
        assert cancel_r.status_code == 200
        assert cancel_r.json()["download_state"] == "cancelled"
        assert cancel_r.json()["ready"] is False


def test_uninstall_asr_models_removes_only_known_artifacts_and_resets_auto_transcribe(
    tmp_path: Path,
) -> None:
    models_dir = tmp_path / "custom_shared_models"
    qwen_dir = models_dir / QWEN_17B_DIRNAME
    qwen_dir.mkdir(parents=True)
    (qwen_dir / "config.json").write_text('{"model_type": "qwen3_asr"}', encoding="utf-8")
    (qwen_dir / "model.safetensors").write_bytes(b"\x01" * 1024)
    vad_path = models_dir / SILERO_VAD_FILENAME
    vad_path.write_bytes(b"vad-bytes")
    vad_part = models_dir / f"{SILERO_VAD_FILENAME}.part"
    vad_part.write_bytes(b"partial")

    # Unrelated user files inside the same folder must NEVER be touched
    unrelated_file = models_dir / "keep_me.txt"
    unrelated_file.write_text("user personal file", encoding="utf-8")
    unrelated_dir = models_dir / "other_model"
    unrelated_dir.mkdir()
    unrelated_nested = unrelated_dir / "notes.txt"
    unrelated_nested.write_text("do not delete", encoding="utf-8")

    downloader = AsrModelDownloader(mlx_installed_fn=lambda: True)
    app = create_app(
        config=AppConfig(mode="sim", data_root=tmp_path),
        model_downloader=downloader,
    )
    with TestClient(app) as client:
        assert (
            client.put(
                "/api/settings",
                json={"asr_models_dir": str(models_dir), "asr_auto_transcribe": True},
            ).status_code
            == 200
        )

        before = client.get("/api/settings/asr-models/status").json()
        assert before["qwen_ready"] is True
        assert before["vad_ready"] is True
        assert before["ready"] is True

        uninstall_r = client.post("/api/settings/asr-models/uninstall")
        assert uninstall_r.status_code == 200
        body = uninstall_r.json()
        assert body["qwen_ready"] is False
        assert body["vad_ready"] is False
        assert body["ready"] is False
        assert body["download_state"] == "idle"

        assert not qwen_dir.exists()
        assert not vad_path.exists()
        assert not vad_part.exists()
        assert unrelated_file.read_text(encoding="utf-8") == "user personal file"
        assert unrelated_nested.read_text(encoding="utf-8") == "do not delete"

        after_settings = client.get("/api/settings").json()
        assert after_settings["asr_auto_transcribe"] is False
