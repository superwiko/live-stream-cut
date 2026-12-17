"""Unit tests for FLV parsing, Enhanced FLV hvc1, 32-bit PTS rebasing, and StreamHub."""

from __future__ import annotations

import asyncio

import pytest

from app.services.media.flv import FLV_HEADER_LEN, FlvParser, FlvTag, StreamHub


def make_flv_header(*, has_audio: bool = True, has_video: bool = True) -> bytes:
    flags = (0x04 if has_audio else 0) | (0x01 if has_video else 0)
    return b"FLV\x01" + bytes([flags]) + (9).to_bytes(4, "big") + (0).to_bytes(4, "big")


def make_flv_tag(tag_type: int, payload: bytes, timestamp_ms: int = 0) -> bytes:
    ts = timestamp_ms & 0xFFFFFFFF
    header = bytearray(11)
    header[0] = tag_type & 0x1F
    header[1:4] = len(payload).to_bytes(3, "big")
    header[4:7] = (ts & 0xFFFFFF).to_bytes(3, "big")
    header[7] = (ts >> 24) & 0xFF
    header[8:11] = b"\x00\x00\x00"
    tag_bytes = bytes(header) + payload
    prev_size = len(tag_bytes).to_bytes(4, "big")
    return tag_bytes + prev_size


def test_h264_and_aac_tag_classification() -> None:
    parser = FlvParser()
    stream = (
        make_flv_header()
        + make_flv_tag(18, b"\x02\x00\x0aonMetaData", 0)
        + make_flv_tag(9, b"\x17\x00\x00\x00\x00\x01\x64\x00", 0)  # AVC sequence header
        + make_flv_tag(8, b"\xaf\x00\x12\x10", 0)  # AAC sequence header
        + make_flv_tag(9, b"\x17\x01\x00\x00\x00\x65\x88", 1000)  # AVC keyframe
        + make_flv_tag(9, b"\x27\x01\x00\x00\x00\x41\x9a", 1033)  # AVC interframe
        + make_flv_tag(8, b"\xaf\x01\xaa\xbb", 1040)  # AAC frame
    )
    tags = parser.feed(stream)
    assert parser.header is not None and len(parser.header) == FLV_HEADER_LEN
    assert len(tags) == 6

    script, v_seq, a_seq, v_kf, v_inter, a_frame = tags
    assert script.is_script and not script.is_keyframe
    assert v_seq.is_video and v_seq.is_sequence_header and not v_seq.is_keyframe
    assert a_seq.is_audio and a_seq.is_sequence_header and not a_seq.is_keyframe
    assert v_kf.is_video and v_kf.is_keyframe and not v_kf.is_sequence_header
    assert v_inter.is_video and not v_inter.is_keyframe and not v_inter.is_ignorable_video_info
    assert a_frame.is_audio and not a_frame.is_sequence_header


def test_enhanced_flv_hvc1_and_metadata_packet_filtering() -> None:
    parser = FlvParser()
    # Enhanced FLV: bit7=1 (0x80), frameType in bits 6..4, packetType in bits 3..0
    # SequenceStart (frameType=1, pktType=0 -> 0x90) + FourCC 'hvc1'
    hvc1_seq = bytes([0x90]) + b"hvc1" + b"\x01\x02\x03"
    # CodedFrames keyframe (frameType=1, pktType=1 -> 0x91) + FourCC 'hvc1'
    hvc1_kf = bytes([0x91]) + b"hvc1" + b"\x00\x00\x00\xde\xad"
    # CodedFramesX keyframe (frameType=1, pktType=3 -> 0x93) + FourCC 'hvc1'
    hvc1_kfx = bytes([0x93]) + b"hvc1" + b"\xbe\xef"
    # Interframe (frameType=2, pktType=1 -> 0xA1)
    hvc1_inter = bytes([0xA1]) + b"hvc1" + b"\x00\x00\x00\x11"
    # PacketTypeMetadata = 4 (e.g. 0xD4 from FFmpeg 8 or 0x94) -> MUST be filtered
    hvc1_meta_d4 = bytes([0xD4]) + b"hvc1" + b"\x02\x00\x00"
    hvc1_meta_94 = bytes([0x94]) + b"hvc1" + b"\x02\x00\x00"

    stream = (
        make_flv_header()
        + make_flv_tag(9, hvc1_seq, 0)
        + make_flv_tag(9, hvc1_meta_d4, 0)
        + make_flv_tag(9, hvc1_meta_94, 10)
        + make_flv_tag(9, hvc1_kf, 100)
        + make_flv_tag(9, hvc1_kfx, 200)
        + make_flv_tag(9, hvc1_inter, 240)
    )
    tags = parser.feed(stream)
    seq, meta_d4, meta_94, kf, kfx, inter = tags

    assert seq.is_sequence_header and not seq.is_keyframe and not seq.is_ignorable_video_info
    assert meta_d4.is_ignorable_video_info and not meta_d4.is_keyframe
    assert meta_94.is_ignorable_video_info and not meta_94.is_keyframe
    assert kf.is_keyframe and not kf.is_ignorable_video_info
    assert kfx.is_keyframe and not kfx.is_ignorable_video_info
    assert not inter.is_keyframe and not inter.is_ignorable_video_info


@pytest.mark.parametrize(
    ("orig_ts", "new_ts"),
    [
        (0, 0),
        (10_800_000, 0),
        (16_777_215, 0),  # max 24-bit (0xFFFFFF)
        (16_777_216, 0),  # 24-bit rollover (0x01000000)
        (25_432_198, 42_000),  # > 24-bit extended timestamp
        (0x12345678, 0x01020304),  # full 32-bit rewrite
        (0xFFFFFFFF, 123),  # max uint32 -> small
    ],
)
def test_flv_32bit_extended_timestamp_parse_and_rebase(orig_ts: int, new_ts: int) -> None:
    payload = b"\x17\x01\x00\x00\x00\x65\x88\x99\xaa"
    raw = make_flv_tag(9, payload, orig_ts)
    parser = FlvParser()
    tags = parser.feed(make_flv_header() + raw)
    assert len(tags) == 1
    tag = tags[0]

    assert tag.timestamp_ms == orig_ts
    rebased = tag.with_timestamp(new_ts)

    # Original tag remains untouched (immutability guarantee)
    assert tag.timestamp_ms == orig_ts
    assert tag.raw == raw

    # Rebased tag has exact new timestamp and identical payload + PreviousTagSize
    assert rebased.timestamp_ms == new_ts
    assert rebased.data == payload
    assert rebased.raw[-4:] == raw[-4:]
    assert rebased.raw[0:4] == raw[0:4]
    assert rebased.raw[8:] == raw[8:]

    # Round-trip re-parse confirms wire validity
    reparsed = FlvParser().feed(make_flv_header() + rebased.raw)
    assert len(reparsed) == 1
    assert reparsed[0].timestamp_ms == new_ts
    assert reparsed[0].data == payload


def test_flv_with_timestamp_clamps_negative_to_zero() -> None:
    raw = make_flv_tag(9, b"\x17\x01\x00\x00\x00\x65", 20_000_000)
    tag = FlvTag(tag_type=9, data=raw[11:-4], raw=raw)
    assert tag.with_timestamp(-500).timestamp_ms == 0


async def test_stream_hub_keyframe_sync_and_metadata_filtering() -> None:
    now_t = 0.0
    hub = StreamHub(max_buffer_sec=2.0, now=lambda: now_t)
    parser = FlvParser()

    hdr = make_flv_header()
    script = make_flv_tag(18, b"\x02\x00\x0aonMetaData", 0)
    v_seq = make_flv_tag(9, bytes([0x90]) + b"hvc1" + b"\x01\x02", 0)
    a_seq = make_flv_tag(8, b"\xaf\x00\x12\x10", 0)
    meta_ignorable = make_flv_tag(9, bytes([0xD4]) + b"hvc1" + b"\x02\x00", 0)
    inter1 = make_flv_tag(9, bytes([0xA1]) + b"hvc1" + b"\x00\x00\x00\x11", 500)
    kf1 = make_flv_tag(9, bytes([0x91]) + b"hvc1" + b"\x00\x00\x00\xaa", 1000)
    audio1 = make_flv_tag(8, b"\xaf\x01\xbb", 1020)

    received: list[bytes] = []

    async def _consumer() -> None:
        async for chunk in hub.subscribe():
            received.append(chunk)
            if len(received) >= 3:
                return

    task = asyncio.create_task(_consumer())
    await asyncio.sleep(0)

    # Feed init + ignorable metadata + pre-keyframe interframe (should be skipped before sync)
    tags_initial = parser.feed(hdr + script + v_seq + a_seq + meta_ignorable + inter1)
    hub.feed_parsed(parser.header, tags_initial)
    await asyncio.sleep(0)
    assert received == []

    # Feed keyframe + audio -> subscriber receives init blob, then keyframe, then audio
    tags_media = parser.feed(kf1 + audio1)
    hub.feed_parsed(parser.header, tags_media)
    await asyncio.wait_for(task, timeout=1.0)

    assert len(received) == 3
    assert received[0] == hdr + script + v_seq + a_seq
    assert meta_ignorable not in received[0]
    assert received[1] == kf1
    assert received[2] == audio1


async def test_stream_hub_disconnects_clients_only_when_seq_header_changes() -> None:
    """Close clients and zero cached init ts on codec switch; keep open on identical repeats."""
    hdr = make_flv_header()
    v_seq_a = b"\x17\x00seqA"
    v_seq_b = b"\x17\x00seqB"
    a_seq_1 = b"\xaf\x00\x12\x10"
    a_seq_2 = b"\xaf\x00\x11\x90"

    hub = StreamHub(now=lambda: 0.0)
    hub.feed(hdr + make_flv_tag(9, v_seq_a, 0) + make_flv_tag(8, a_seq_1, 0))

    chunks: list[bytes] = []

    async def _reader() -> None:
        async for chunk in hub.subscribe():
            chunks.append(chunk)

    task = asyncio.create_task(_reader())
    await asyncio.sleep(0.02)

    # 1. Identical video & audio sequence headers repeated at later ts -> client stays connected
    hub.feed(
        make_flv_tag(9, v_seq_a, 5000)
        + make_flv_tag(8, a_seq_1, 5005)
        + make_flv_tag(9, b"\x17\x01kf1", 5010)
    )
    await asyncio.sleep(0.02)
    assert not task.done()
    assert len(chunks) >= 2

    # 2. Different video sequence header (camera switch) at non-zero ts -> closes active client
    hub.feed(make_flv_tag(9, v_seq_b, 9000))
    await asyncio.wait_for(task, timeout=1.0)
    assert task.done()

    # 3. Reconnecting client receives updated seqB with timestamp zeroed to 0 ms (not 9000 ms)
    chunks2: list[bytes] = []

    async def _reader2() -> None:
        async for chunk in hub.subscribe():
            chunks2.append(chunk)

    task2 = asyncio.create_task(_reader2())
    await asyncio.sleep(0.02)
    assert len(chunks2) == 1
    init_tags = FlvParser().feed(chunks2[0])
    video_inits = [t for t in init_tags if t.is_video and t.is_sequence_header]
    assert len(video_inits) == 1
    assert video_inits[0].data == v_seq_b
    assert video_inits[0].timestamp_ms == 0
    assert v_seq_a not in chunks2[0]

    # 4. Different audio sequence header at non-zero ts -> closes client & zeros timestamp
    hub.feed(make_flv_tag(8, a_seq_2, 12_345))
    await asyncio.wait_for(task2, timeout=1.0)
    assert task2.done()

    chunks3: list[bytes] = []

    async def _reader3() -> None:
        async for chunk in hub.subscribe():
            chunks3.append(chunk)
            break

    await asyncio.wait_for(_reader3(), timeout=1.0)
    init_tags_3 = FlvParser().feed(chunks3[0])
    audio_inits = [t for t in init_tags_3 if t.is_audio and t.is_sequence_header]
    assert len(audio_inits) == 1
    assert audio_inits[0].data == a_seq_2
    assert audio_inits[0].timestamp_ms == 0

    # 5. reset() clears _init_data so a fresh stream never false-closes on initial header
    hub.reset()
    hub.feed(hdr + make_flv_tag(9, v_seq_a, 100))
    chunks4: list[bytes] = []

    async def _reader4() -> None:
        async for chunk in hub.subscribe():
            chunks4.append(chunk)

    task4 = asyncio.create_task(_reader4())
    await asyncio.sleep(0.02)
    hub.feed(make_flv_tag(9, v_seq_a, 2000) + make_flv_tag(9, b"\x17\x01kf2", 2010))
    await asyncio.sleep(0.02)
    assert not task4.done()
    assert len(chunks4) >= 2
    task4.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task4
