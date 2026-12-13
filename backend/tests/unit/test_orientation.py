"""Unit tests for rotation-aware orientation geometry and ffprobe JSON parsing."""

from __future__ import annotations

import asyncio
import os
import stat
from pathlib import Path
from typing import Any

import pytest

from app.services.media.probe import (
    ProbeError,
    compute_display_geometry,
    parse_ffmpeg_version,
    parse_ffprobe_output,
    probe_stream,
)


@pytest.mark.parametrize(
    ("coded_w", "coded_h", "rotation", "exp_w", "exp_h", "exp_orient"),
    [
        (1080, 1920, 0, 1080, 1920, "portrait"),
        (1920, 1080, 0, 1920, 1080, "landscape"),
        (1920, 1080, 90, 1080, 1920, "portrait"),
        (1920, 1080, -90, 1080, 1920, "portrait"),
        (1920, 1080, 180, 1920, 1080, "landscape"),
        (1920, 1080, -180, 1920, 1080, "landscape"),
        (1920, 1080, 270, 1080, 1920, "portrait"),
        (1920, 1080, -270, 1080, 1920, "portrait"),
        (1080, 1920, 90, 1920, 1080, "landscape"),
        (1080, 1920, -90, 1920, 1080, "landscape"),
        (1080, 1080, 0, 1080, 1080, "landscape"),  # square treated as landscape (w >= h)
    ],
)
def test_compute_display_geometry(
    coded_w: int,
    coded_h: int,
    rotation: int,
    exp_w: int,
    exp_h: int,
    exp_orient: str,
) -> None:
    dw, dh, orient = compute_display_geometry(coded_w, coded_h, rotation)
    assert (dw, dh, orient) == (exp_w, exp_h, exp_orient)


def test_parse_ffprobe_output_with_side_data_rotation_and_hevc() -> None:
    payload = {
        "streams": [
            {
                "codec_type": "video",
                "codec_name": "hevc",
                "width": 1920,
                "height": 1080,
                "r_frame_rate": "60/1",
                "avg_frame_rate": "60/1",
                "bit_rate": "5200000",
                "side_data_list": [
                    {
                        "side_data_type": "Display Matrix",
                        "rotation": -90,
                    }
                ],
            },
            {
                "codec_type": "audio",
                "codec_name": "aac",
                "sample_rate": "44100",
            },
        ],
        "format": {
            "format_name": "flv",
            "bit_rate": "5328000",
        },
    }
    meta = parse_ffprobe_output(
        payload,
        stream_url="https://pull.example/live.flv",
        protocol="flv",
        quality_label="ORIGIN",
    )
    assert meta.coded_width == 1920
    assert meta.coded_height == 1080
    assert meta.rotation == 270
    assert meta.display_width == 1080
    assert meta.display_height == 1920
    assert meta.orientation == "portrait"
    assert meta.fps == 60.0
    assert meta.video_codec == "hevc"
    assert meta.audio_codec == "aac"
    assert meta.bitrate_bps == 5_200_000
    assert meta.quality_label == "ORIGIN"


def test_parse_ffprobe_output_with_tags_rotate_and_avg_fps_fallback() -> None:
    payload = {
        "streams": [
            {
                "codec_type": "video",
                "codec_name": "h264",
                "width": 1080,
                "height": 1920,
                "r_frame_rate": "1000/1",  # bogus container tbn -> fallback to avg_frame_rate
                "avg_frame_rate": "30000/1001",
                "tags": {"rotate": "90"},
            }
        ],
        "format": {"bit_rate": "2800000"},
    }
    meta = parse_ffprobe_output(payload, stream_url="https://pull.example/a.m3u8", protocol="hls")
    assert meta.rotation == 90
    assert meta.display_width == 1920
    assert meta.display_height == 1080
    assert meta.orientation == "landscape"
    assert meta.fps == 29.97
    assert meta.bitrate_bps == 2_800_000
    assert meta.audio_codec == ""


def test_parse_ffprobe_output_rejects_audio_only() -> None:
    payload = {"streams": [{"codec_type": "audio", "codec_name": "aac"}]}
    with pytest.raises(ProbeError, match="no video stream"):
        parse_ffprobe_output(payload)


def test_parse_ffmpeg_version() -> None:
    assert parse_ffmpeg_version("ffmpeg version 8.1 Copyright (c) 2000-2026") == (
        "8.1",
        (8, 1),
        True,
    )
    assert parse_ffmpeg_version("ffmpeg version n6.1.2-static") == ("6.1.2", (6, 1), True)
    assert parse_ffmpeg_version("ffmpeg version 6.0.1 Copyright") == ("6.0.1", (6, 0), False)
    assert parse_ffmpeg_version("ffmpeg version 5.1.4") == ("5.1.4", (5, 1), False)


async def test_probe_stream_timeout_terminates_and_reaps_subprocess(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_probe = tmp_path / "fake_ffprobe.sh"
    fake_probe.write_text("#!/bin/sh\nexec sleep 30\n", encoding="utf-8")
    fake_probe.chmod(fake_probe.stat().st_mode | stat.S_IEXEC)

    spawned: list[asyncio.subprocess.Process] = []
    real_exec = asyncio.create_subprocess_exec

    async def _spy_exec(*args: Any, **kwargs: Any) -> asyncio.subprocess.Process:
        proc = await real_exec(*args, **kwargs)
        spawned.append(proc)
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _spy_exec)

    with pytest.raises(ProbeError, match="timed out"):
        await probe_stream(
            "https://example.invalid/stream.flv",
            timeout_sec=0.5,
            ffprobe_path=fake_probe,
        )

    assert len(spawned) == 1
    proc = spawned[0]
    assert proc.returncode is not None
    with pytest.raises(ProcessLookupError):
        os.kill(proc.pid, 0)
