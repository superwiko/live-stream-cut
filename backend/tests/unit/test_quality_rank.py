"""Unit tests for Douyin multi-tier stream_data parsing, audio filtering, and quality ranking."""

from __future__ import annotations

import json

from app.services.adapters.base import StreamCandidate
from app.services.adapters.douyin import (
    is_audio_only_url,
    parse_enter_response,
    parse_stream_data_json,
    rank_candidates,
)
from app.services.adapters.douyin_selectors import parse_room_ref, resolve_room_url


def _make_sample_stream_data() -> str:
    inner = {
        "common": {"session_id": "abc"},
        "data": {
            "sd1": {
                "main": {
                    "flv": "https://pull.douyincdn.com/live/stream_sd1.flv",
                    "hls": "https://pull.douyincdn.com/live/stream_sd1.m3u8",
                    "sdk_params": json.dumps(
                        {"resolution": "540x960", "VBitrate": 1000000, "fps": 30, "vcodec": "h264"}
                    ),
                }
            },
            "full_hd1": {
                "main": {
                    "flv": "https://pull.douyincdn.com/live/stream_fhd.flv",
                    "hls": "https://pull.douyincdn.com/live/stream_fhd.m3u8",
                    "sdk_params": json.dumps(
                        {
                            "resolution": "1080x1920",
                            "VBitrate": 4000000,
                            "fps": 30,
                            "vcodec": "h264",
                        }
                    ),
                }
            },
            "origin": {
                "main": {
                    "flv": "https://pull.douyincdn.com/live/stream_origin.flv",
                    "hls": "https://pull.douyincdn.com/live/stream_origin.m3u8",
                    "sdk_params": json.dumps(
                        {
                            "resolution": "1080x1920",
                            "VBitrate": 6500000,
                            "fps": 60,
                            "vcodec": "h265",
                        }
                    ),
                }
            },
            "ao": {
                "main": {
                    "flv": "https://pull.douyincdn.com/live/stream_ao.flv?only_audio=1",
                    "hls": "https://pull.douyincdn.com/live/stream_ao.m3u8",
                    "sdk_params": "{}",
                }
            },
        },
    }
    return json.dumps(inner)


def test_parse_stream_data_and_rank_prefers_origin_pixels_fps_flv() -> None:
    raw = _make_sample_stream_data()
    candidates = parse_stream_data_json(raw, headers={"Referer": "https://live.douyin.com/"})

    # Audio-only tier must be excluded
    assert all(not is_audio_only_url(c.url) for c in candidates)
    assert all(c.quality_key != "ao" for c in candidates)
    assert len(candidates) == 6  # 3 tiers * (flv + hls)

    ranked = rank_candidates(candidates)
    assert ranked[0].quality_key == "origin"
    assert ranked[0].protocol == "flv"
    assert ranked[0].declared_width == 1080
    assert ranked[0].declared_height == 1920
    assert ranked[0].declared_fps == 60.0
    assert ranked[0].declared_bitrate == 6500000
    assert ranked[0].vcodec_hint == "h265"

    # Next should be origin HLS (same pixels & fps & origin tier, HLS below FLV)
    assert ranked[1].quality_key == "origin"
    assert ranked[1].protocol == "hls"

    # Then full_hd1 FLV (same pixels, lower fps 30)
    assert ranked[2].quality_key == "full_hd1"
    assert ranked[2].protocol == "flv"

    # Last should be sd1 HLS
    assert ranked[-1].quality_key == "sd1"
    assert ranked[-1].protocol == "hls"


def test_parse_enter_response_extracts_metadata_and_fallback_maps() -> None:
    payload = {
        "status_code": 0,
        "data": {
            "data": [
                {
                    "id_str": "741234567890",
                    "title": "新品发布会现场",
                    "status": 2,
                    "owner": {"nickname": "测试主播A"},
                    "stream_url": {
                        "live_core_sdk_data": {
                            "pull_data": {
                                "stream_data": _make_sample_stream_data(),
                            }
                        },
                        "flv_pull_url": {
                            "ORIGIN": "https://pull.douyincdn.com/live/stream_origin.flv",
                            "UHD": "https://pull.douyincdn.com/live/stream_uhd_extra.flv",
                            "AO": "https://pull.douyincdn.com/live/stream_extra_ao.flv",
                        },
                    },
                }
            ]
        },
    }
    result = parse_enter_response(payload)
    assert result.room_title == "新品发布会现场"
    assert result.anchor_name == "测试主播A"
    assert result.room_id == "741234567890"
    assert result.live_status == 2

    urls = [c.url for c in result.candidates]
    assert "https://pull.douyincdn.com/live/stream_origin.flv" in urls
    assert "https://pull.douyincdn.com/live/stream_uhd_extra.flv" in urls
    assert "https://pull.douyincdn.com/live/stream_extra_ao.flv" not in urls
    # Deduplicated origin URL retains sdk_params resolution/fps from stream_data
    ranked = rank_candidates(result.candidates)
    assert ranked[0].url == "https://pull.douyincdn.com/live/stream_origin.flv"
    assert ranked[0].declared_width == 1080


def test_rank_candidates_strict_ordering_rules() -> None:
    cands = [
        # Audio-only streams MUST be stripped
        StreamCandidate(
            url="https://cdn.example/s_ao.flv",
            protocol="flv",
            quality_key="origin",
            declared_width=3840,
            declared_height=2160,
        ),
        StreamCandidate(
            url="https://cdn.example/s.flv?only_audio=1",
            protocol="flv",
            quality_key="origin",
            declared_width=3840,
            declared_height=2160,
        ),
        # Lower pixels (720p) even if origin
        StreamCandidate(
            url="https://cdn.example/720p_origin.flv",
            protocol="flv",
            quality_key="origin",
            declared_width=720,
            declared_height=1280,
            declared_fps=60,
            declared_bitrate=3_000_000,
        ),
        # 1080p 30fps origin
        StreamCandidate(
            url="https://cdn.example/1080p30_origin.flv",
            protocol="flv",
            quality_key="origin",
            declared_width=1080,
            declared_height=1920,
            declared_fps=30,
            declared_bitrate=8_000_000,
        ),
        # 1080p 60fps uhd
        StreamCandidate(
            url="https://cdn.example/1080p60_uhd.flv",
            protocol="flv",
            quality_key="uhd",
            declared_width=1080,
            declared_height=1920,
            declared_fps=60,
            declared_bitrate=5_000_000,
        ),
        # 1080p 60fps origin HLS
        StreamCandidate(
            url="https://cdn.example/1080p60_origin.m3u8",
            protocol="hls",
            quality_key="origin",
            declared_width=1080,
            declared_height=1920,
            declared_fps=60,
            declared_bitrate=6_000_000,
        ),
        # 1080p 60fps origin FLV lower bitrate
        StreamCandidate(
            url="https://cdn.example/1080p60_origin_lowbr.flv",
            protocol="flv",
            quality_key="origin",
            declared_width=1080,
            declared_height=1920,
            declared_fps=60,
            declared_bitrate=4_500_000,
        ),
        # 1080p 60fps origin FLV higher bitrate -> WINNER
        StreamCandidate(
            url="https://cdn.example/1080p60_origin_highbr.flv",
            protocol="flv",
            quality_key="origin",
            declared_width=1080,
            declared_height=1920,
            declared_fps=60,
            declared_bitrate=6_500_000,
        ),
    ]
    ranked = rank_candidates(cands)
    assert [c.url.rsplit("/", 1)[-1] for c in ranked] == [
        "1080p60_origin_highbr.flv",
        "1080p60_origin_lowbr.flv",
        "1080p60_origin.m3u8",
        "1080p60_uhd.flv",
        "1080p30_origin.flv",
        "720p_origin.flv",
    ]


def test_parse_room_ref_variants() -> None:
    assert parse_room_ref("123456789") == ("123456789", "")
    assert parse_room_ref("123456789 (官方旗舰店)") == ("123456789", "官方旗舰店")
    assert parse_room_ref("123456789（主播小张）") == ("123456789", "主播小张")
    assert parse_room_ref("https://live.douyin.com/987654321?from=web") == ("987654321", "")
    assert parse_room_ref(
        "4.87 复刻此链接打开抖音直播 https://live.douyin.com/555666777?enter_from=share 一起看"
    ) == ("555666777", "")
    assert parse_room_ref("点击打开 https://v.douyin.com/iXyZ123/ 围观") == (
        "https://v.douyin.com/iXyZ123/",
        "",
    )
    assert resolve_room_url("123456789 (测试)") == "https://live.douyin.com/123456789"
    assert resolve_room_url("https://v.douyin.com/iXyZ123/") == "https://v.douyin.com/iXyZ123/"
