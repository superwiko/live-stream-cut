"""High-precision offline subtitle transcription engine (Silero VAD + local MLX Qwen3-ASR).

Pipeline:
1. Extract 16 kHz mono ``s16le`` PCM from a single ``.mp4``/``.flv`` or multi-part ``raw/*.flv``.
2. Segment speech spans via Silero VAD v5 ONNX (512-sample window + 64-sample context) with
   automatic pure-Python RMS energy fallback when ONNX weights/runtime are unavailable.
3. Transcribe spans sequentially via local MLX ``Qwen3-ASR`` (``mlx-audio``) with optional
   hotword biasing (``Vocabulary: ...``), offloaded via ``asyncio.to_thread``.
4. Post-process long cues into readable subtitle lines and atomically write ``.srt``, ``.txt``,
   and ``.transcript.json`` artifacts.
5. Automatically unload MLX model weights and clear Metal cache after an idle timeout.
"""

from __future__ import annotations

import array
import asyncio
import contextlib
import gc
import importlib
import importlib.util
import json
import logging
import math
import os
import re
import tempfile
import unicodedata
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, Protocol

from app.config import strip_proxy_env
from app.core.paths import detect_ffmpeg
from app.schemas.models import SubtitleTargetKind, ToolCheckModel

log = logging.getLogger("subtitle_asr")

SAMPLE_RATE = 16000
SAMPLE_WIDTH = 2  # 16-bit signed little-endian mono PCM
BYTES_PER_MS = SAMPLE_RATE * SAMPLE_WIDTH // 1000  # 32 bytes/ms
FRAME_SAMPLES = 512  # Silero v5 window @16 kHz (32 ms)
FRAME_BYTES = FRAME_SAMPLES * SAMPLE_WIDTH  # 1024 bytes
FRAME_MS = FRAME_SAMPLES * 1000 // SAMPLE_RATE  # 32 ms
CONTEXT_SAMPLES = 64
SILERO_VAD_FILENAME = "silero_vad.onnx"
DEFAULT_ASR_MODEL_NAME = "Qwen3-ASR-1.7B-6bit"
TRANSCRIPT_SCHEMA_VERSION = 1

ProbFn = Callable[[bytes], float]
TranscribeFn = Callable[[bytes, Sequence[str]], str]

_VOCAB_ECHO_RE = re.compile(r"^\s*vocabulary\s*:", re.IGNORECASE)
_WHITESPACE_RE = re.compile(r"\s+")
_PUNCT_ONLY_RE = re.compile(
    r"""^[\s\.,!?;:'"()\[\]{}\-—…·~`@#$%^&*+=|\\/<>，。！？；：、（）【】《》“”‘’「」『』·～]+$"""
)
_CLAUSE_SPLIT_RE = re.compile(r"([^，。！？；、,!?;]+[，。！？；、,!?;]*)")
_ECHO_DELIM_RE = re.compile(r"[,，、;；\n\r]+")
_NON_WORD_RE = re.compile(r"[\W_]+")
_EDGE_WRAP_CHARS = " \t\r\n.,!?;:'\"()[]{}，。！？；：、（）【】《》“”‘’「」『』"


class SubtitleAsrError(RuntimeError):
    """Raised when audio extraction, VAD, ASR inference, or subtitle writing fails."""


@dataclass(frozen=True)
class SpeechSpan:
    """Detected speech interval in milliseconds relative to the start of the audio."""

    start_ms: int
    end_ms: int

    @property
    def duration_ms(self) -> int:
        return max(0, self.end_ms - self.start_ms)


@dataclass(frozen=True)
class SubtitleCue:
    """One formatted subtitle cue ready for SRT/TXT/JSON output."""

    index: int
    start_ms: int
    end_ms: int
    text: str


@dataclass(frozen=True)
class SubtitleTranscript:
    """Structured offline transcript written to ``<stem>.transcript.json``."""

    version: int
    model: str
    language: str
    hotwords: tuple[str, ...]
    duration_ms: int
    segments: tuple[SubtitleCue, ...]


@dataclass(frozen=True)
class SubtitleArtifactPaths:
    """Paths of the three atomically written subtitle artifacts."""

    srt_path: Path
    txt_path: Path
    json_path: Path


@dataclass(frozen=True)
class SubtitleJob:
    """Queued asynchronous subtitle transcription job."""

    target_kind: SubtitleTargetKind
    target_id: str
    session_id: str
    media_paths: tuple[Path, ...]
    output_dir: Path
    output_stem: str
    models_dir: Path
    model_name: str
    hotwords: tuple[str, ...] = ()
    language: str = "Chinese"


@dataclass(frozen=True)
class SubtitleJobResult:
    """Progress / completion notification emitted by ``SubtitleWorker``."""

    job: SubtitleJob
    status: Literal["running", "ready", "failed"]
    srt_name: str | None = None
    txt_name: str | None = None
    json_name: str | None = None
    error: str | None = None
    transcript: SubtitleTranscript | None = None


SubtitleUpdateCallback = Callable[[SubtitleJobResult], Awaitable[None]]


class TranscriberProtocol(Protocol):
    """Minimal synchronous transcriber interface supporting lazy loading & memory unloading."""

    @property
    def is_loaded(self) -> bool: ...

    def transcribe_pcm(self, pcm: bytes, hotwords: Sequence[str] = ()) -> str: ...

    def unload(self) -> None: ...


def _escape_concat_path(path: Path) -> str:
    return str(path.resolve()).replace("'", "'\\''")


async def _reap_process(proc: asyncio.subprocess.Process) -> None:
    if proc.returncode is not None:
        return
    with contextlib.suppress(ProcessLookupError, OSError):
        proc.terminate()
    try:
        await asyncio.wait_for(proc.wait(), timeout=2.0)
        return
    except TimeoutError:
        pass
    with contextlib.suppress(ProcessLookupError, OSError):
        proc.kill()
    with contextlib.suppress(Exception):
        await proc.wait()


async def extract_audio_16k_pcm(
    media_paths: Sequence[Path],
    *,
    ffmpeg_path: Path | None = None,
    timeout_sec: float = 300.0,
) -> bytes:
    """Extract 16 kHz mono ``s16le`` PCM audio from one or more media files via FFmpeg."""
    if not media_paths:
        raise SubtitleAsrError("未提供用于字幕识别的音视频文件")

    valid_paths: list[Path] = []
    for p in media_paths:
        resolved = p.resolve()
        if not resolved.is_file() or resolved.stat().st_size <= 0:
            log.warning("Missing or empty media file for subtitle extraction: %s", p)
            raise SubtitleAsrError("找不到对应的视频文件，无法识别字幕")
        valid_paths.append(resolved)

    ffmpeg_bin = ffmpeg_path or detect_ffmpeg()
    if ffmpeg_bin is None:
        log.warning("ffmpeg binary not found for subtitle extraction (dev: brew install ffmpeg)")
        raise SubtitleAsrError("视频处理组件缺失，请重新安装 LiveCut")

    with tempfile.TemporaryDirectory(prefix="lsc_asr_audio_") as tmp_dir:
        if len(valid_paths) == 1:
            cmd = [
                str(ffmpeg_bin),
                "-hide_banner",
                "-loglevel",
                "error",
                "-nostdin",
                "-i",
                str(valid_paths[0]),
                "-vn",
                "-ac",
                "1",
                "-ar",
                str(SAMPLE_RATE),
                "-f",
                "s16le",
                "-acodec",
                "pcm_s16le",
                "pipe:1",
            ]
        else:
            list_txt = Path(tmp_dir) / "list.txt"
            lines = [f"file '{_escape_concat_path(p)}'\n" for p in valid_paths]
            list_txt.write_text("".join(lines), encoding="utf-8")
            cmd = [
                str(ffmpeg_bin),
                "-hide_banner",
                "-loglevel",
                "error",
                "-nostdin",
                "-f",
                "concat",
                "-safe",
                "0",
                "-i",
                str(list_txt),
                "-vn",
                "-ac",
                "1",
                "-ar",
                str(SAMPLE_RATE),
                "-f",
                "s16le",
                "-acodec",
                "pcm_s16le",
                "pipe:1",
            ]

        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=strip_proxy_env(),
        )
        try:
            stdout_bytes, stderr_bytes = await asyncio.wait_for(
                proc.communicate(), timeout=timeout_sec
            )
        except TimeoutError as exc:
            await _reap_process(proc)
            log.warning("FFmpeg audio extraction timed out after %gs", timeout_sec)
            raise SubtitleAsrError("音频提取超时，请稍后重试") from exc
        except BaseException:
            await _reap_process(proc)
            raise

    if proc.returncode != 0:
        err_text = stderr_bytes.decode("utf-8", errors="replace").strip()
        log.warning(
            "FFmpeg audio extraction failed (rc=%s): %s",
            proc.returncode,
            err_text or "unknown error",
        )
        raise SubtitleAsrError("音频提取失败，请检查视频文件后重试")

    return stdout_bytes


def rms_energy_prob(frame: bytes) -> float:
    """Pure-Python normalized RMS energy speech-probability fallback in ``[0.0, 1.0]``."""
    n_samples = len(frame) // SAMPLE_WIDTH
    if n_samples <= 0:
        return 0.0
    samples = array.array("h")
    samples.frombytes(frame[: n_samples * SAMPLE_WIDTH])
    sum_sq = 0.0
    for s in samples:
        norm = s / 32768.0
        sum_sq += norm * norm
    rms = math.sqrt(sum_sq / n_samples)
    # Typical speech RMS ~0.02-0.15; silence < 0.005 -> map 0.03 RMS to ~1.0.
    return min(1.0, rms / 0.03)


class SileroVadRunner:
    """Stateful Silero VAD v5 ONNX runner over 512-sample (32 ms @ 16 kHz) frames."""

    def __init__(self, model_path: Path) -> None:
        self._model_path = model_path
        self._session: Any = None
        self._np: Any = None
        self._state: Any = None
        self._context: Any = None

    @property
    def model_path(self) -> Path:
        return self._model_path

    def available(self) -> bool:
        return (
            self._model_path.is_file()
            and self._model_path.stat().st_size > 0
            and importlib.util.find_spec("onnxruntime") is not None
            and importlib.util.find_spec("numpy") is not None
        )

    def load(self) -> None:
        if self._session is not None:
            return
        ort = importlib.import_module("onnxruntime")
        self._np = importlib.import_module("numpy")
        opts = ort.SessionOptions()
        opts.inter_op_num_threads = 1
        opts.intra_op_num_threads = 1
        self._session = ort.InferenceSession(
            str(self._model_path),
            sess_options=opts,
            providers=["CPUExecutionProvider"],
        )
        self.reset()

    def reset(self) -> None:
        if self._np is None:
            return
        np = self._np
        self._state = np.zeros((2, 1, 128), dtype=np.float32)
        self._context = np.zeros((1, CONTEXT_SAMPLES), dtype=np.float32)

    def __call__(self, frame: bytes) -> float:
        if self._session is None:
            self.load()
        np = self._np
        if len(frame) < FRAME_BYTES:
            frame = frame + b"\x00" * (FRAME_BYTES - len(frame))
        elif len(frame) > FRAME_BYTES:
            frame = frame[:FRAME_BYTES]
        x = np.frombuffer(frame, dtype=np.int16).astype(np.float32).reshape(1, -1) / 32768.0
        inp = np.concatenate([self._context, x], axis=1)
        out, self._state = self._session.run(
            None,
            {"input": inp, "state": self._state, "sr": np.array(SAMPLE_RATE, dtype=np.int64)},
        )
        self._context = inp[:, -CONTEXT_SAMPLES:]
        return float(out.reshape(-1)[0])

    def close(self) -> None:
        self._session = None
        self._state = None
        self._context = None


def segment_pcm_to_spans(
    pcm: bytes,
    *,
    prob_fn: ProbFn | None = None,
    silence_ms: int = 550,
    threshold: float = 0.45,
    min_speech_ms: int = 250,
    max_segment_ms: int = 12000,
    pad_ms: int = 160,
) -> list[SpeechSpan]:
    """Segment 16 kHz mono s16le PCM into non-overlapping padded ``SpeechSpan`` intervals.

    - Tracks speech frames above ``threshold`` and cuts after ``silence_ms`` of trailing silence.
    - Discards short bursts shorter than ``min_speech_ms``.
    - Splits continuous speech longer than ``max_segment_ms`` at the lowest-probability /
      lowest-energy dip in the trailing half of the window.
    - Expands each span by ``pad_ms`` on both ends while clamping midpoints so adjacent spans
      never overlap.
    """
    total_samples = len(pcm) // SAMPLE_WIDTH
    if total_samples <= 0:
        return []
    total_ms = int(round(total_samples * 1000 / SAMPLE_RATE))
    if total_ms <= 0:
        return []

    aligned_len = total_samples * SAMPLE_WIDTH
    frames: list[bytes] = []
    for offset in range(0, aligned_len, FRAME_BYTES):
        chunk = pcm[offset : offset + FRAME_BYTES]
        if len(chunk) < FRAME_BYTES:
            chunk = chunk + b"\x00" * (FRAME_BYTES - len(chunk))
        frames.append(chunk)

    fn = prob_fn if prob_fn is not None else rms_energy_prob
    probs: list[float] = [float(fn(frame)) for frame in frames]

    silence_frames_needed = max(1, math.ceil(silence_ms / FRAME_MS))
    min_speech_frames = max(1, math.ceil(min_speech_ms / FRAME_MS))
    max_seg_frames = max(min_speech_frames, max(1, int(max_segment_ms // FRAME_MS)))

    raw_frame_spans: list[tuple[int, int]] = []
    in_speech = False
    seg_start = 0
    last_speech_frame = 0
    speech_count = 0
    silent_run = 0

    for idx, prob in enumerate(probs):
        is_speech = prob >= threshold
        if not in_speech:
            if is_speech:
                in_speech = True
                seg_start = idx
                last_speech_frame = idx
                speech_count = 1
                silent_run = 0
            continue

        if is_speech:
            last_speech_frame = idx
            speech_count += 1
            silent_run = 0
        else:
            silent_run += 1
            if silent_run >= silence_frames_needed:
                if speech_count >= min_speech_frames:
                    raw_frame_spans.append((seg_start, last_speech_frame + 1))
                in_speech = False
                speech_count = 0
                silent_run = 0

    if in_speech and speech_count >= min_speech_frames:
        raw_frame_spans.append((seg_start, last_speech_frame + 1))

    if not raw_frame_spans:
        return []

    # Split overly long continuous spans at natural low-probability / low-energy dips.
    split_frame_spans: list[tuple[int, int]] = []
    for s_f, e_f in raw_frame_spans:
        cur = s_f
        while e_f - cur > max_seg_frames:
            search_lo = cur + max(min_speech_frames, max_seg_frames // 2)
            search_hi = min(e_f - 1, cur + max_seg_frames)
            if search_lo > search_hi:
                cut_f = cur + max_seg_frames
            else:
                best_f = search_hi
                best_score = (float("inf"), float("inf"))
                for f_idx in range(search_lo, search_hi + 1):
                    # Smooth probability over a 3-frame neighborhood to avoid single-frame spikes.
                    lo_n = max(cur, f_idx - 1)
                    hi_n = min(e_f - 1, f_idx + 1)
                    avg_p = sum(probs[lo_n : hi_n + 1]) / (hi_n - lo_n + 1)
                    energy = rms_energy_prob(frames[f_idx])
                    score = (avg_p, energy)
                    if score < best_score:
                        best_score = score
                        best_f = f_idx
                cut_f = best_f
            if cut_f <= cur:
                cut_f = cur + max_seg_frames
            split_frame_spans.append((cur, cut_f))
            cur = cut_f
        if e_f > cur:
            split_frame_spans.append((cur, e_f))

    # Convert to ms and apply protective pad_ms margins without overlapping neighbors.
    raw_ms: list[tuple[int, int]] = [
        (s_f * FRAME_MS, min(total_ms, e_f * FRAME_MS)) for s_f, e_f in split_frame_spans
    ]
    eff_pad = max(0, int(pad_ms))
    padded: list[list[int]] = [
        [max(0, s - eff_pad), min(total_ms, e + eff_pad)] for s, e in raw_ms
    ]

    for idx in range(len(padded) - 1):
        if padded[idx][1] > padded[idx + 1][0]:
            mid = (raw_ms[idx][1] + raw_ms[idx + 1][0]) // 2
            padded[idx][1] = mid
            padded[idx + 1][0] = mid

    return [
        SpeechSpan(start_ms=item[0], end_ms=item[1])
        for item in padded
        if item[1] > item[0]
    ]


def format_qwen_system_prompt(hotwords: Sequence[str]) -> str | None:
    """Format custom hotwords using Qwen3-ASR's native ``Vocabulary: ...`` system prompt."""
    seen: set[str] = set()
    cleaned: list[str] = []
    for word in hotwords:
        w = word.strip()
        if w and w not in seen:
            seen.add(w)
            cleaned.append(w)
    if not cleaned:
        return None
    return f"Vocabulary: {', '.join(cleaned)}."


def _norm_hotword(raw: str) -> str:
    return _WHITESPACE_RE.sub(" ", unicodedata.normalize("NFKC", raw)).strip().casefold()


def is_hotword_echo(text: str, hotwords: Sequence[str]) -> bool:
    """Detect Qwen3-ASR hallucinations that echo the injected hotword vocabulary list."""
    if not text or not text.strip() or not hotwords:
        return False
    hw_norm: set[str] = set()
    max_words = 1
    for word in hotwords:
        nw = _norm_hotword(word)
        if nw:
            hw_norm.add(nw)
            wc = len(nw.split(" "))
            if wc > max_words:
                max_words = wc
    if not hw_norm:
        return False

    matched = 0
    total = 0
    matched_chars = 0
    unmatched_chars = 0

    for piece in _ECHO_DELIM_RE.split(text):
        cleaned = _norm_hotword(piece.strip(_EDGE_WRAP_CHARS))
        if not cleaned:
            continue
        if cleaned in hw_norm:
            matched += 1
            total += 1
            matched_chars += len(_NON_WORD_RE.sub("", cleaned))
            continue
        words = cleaned.split(" ")
        if len(words) == 1:
            total += 1
            unmatched_chars += len(_NON_WORD_RE.sub("", cleaned))
            continue
        idx = 0
        n = len(words)
        while idx < n:
            hit_len = 0
            limit = min(max_words, n - idx)
            for span in range(limit, 0, -1):
                cand = " ".join(words[idx : idx + span])
                if cand in hw_norm:
                    hit_len = span
                    break
            if hit_len > 0:
                matched += 1
                total += 1
                matched_chars += len(_NON_WORD_RE.sub("", " ".join(words[idx : idx + hit_len])))
                idx += hit_len
            else:
                total += 1
                unmatched_chars += len(_NON_WORD_RE.sub("", words[idx]))
                idx += 1

    if total < 3 or matched < 3 or (matched / total) < 0.8:
        return False
    if unmatched_chars <= 2:
        return True
    return matched_chars >= 6 and (matched_chars / max(1, matched_chars + unmatched_chars)) >= 0.85


def clean_asr_text(raw: str, hotwords: Sequence[str] = ()) -> str:
    """Normalize ASR output, stripping echoed ``Vocabulary:`` prompts and hotword hallucinations."""
    text = raw.strip()
    if not text:
        return ""
    if _VOCAB_ECHO_RE.match(text):
        if "\n" in text:
            lines = [ln.strip() for ln in text.splitlines()[1:] if ln.strip()]
            text = " ".join(lines).strip()
        else:
            return ""
    text = _WHITESPACE_RE.sub(" ", text).strip()
    if not text or _PUNCT_ONLY_RE.match(text):
        return ""
    if hotwords and is_hotword_echo(text, hotwords):
        return ""
    return text


def is_valid_qwen_model_dir(model_dir: Path) -> bool:
    """Return True when ``model_dir`` contains ``config.json`` and at least one safetensors file."""
    return (
        model_dir.is_dir()
        and (model_dir / "config.json").is_file()
        and any(model_dir.glob("*.safetensors"))
    )


def check_asr_environment(models_dir: Path, model_name: str) -> ToolCheckModel:
    """Inspect local MLX Qwen3-ASR + Silero VAD readiness without loading any weights."""
    has_mlx_audio = importlib.util.find_spec("mlx_audio") is not None
    has_numpy = importlib.util.find_spec("numpy") is not None
    has_ort = importlib.util.find_spec("onnxruntime") is not None

    model_dir = models_dir / model_name
    vad_path = models_dir / SILERO_VAD_FILENAME
    has_vad_file = vad_path.is_file() and vad_path.stat().st_size > 0

    if not has_mlx_audio or not has_numpy:
        missing = [
            name
            for name, ok in (("mlx-audio", has_mlx_audio), ("numpy", has_numpy))
            if not ok
        ]
        log.debug(
            "Optional local ASR dependencies missing (%s); dev install: make install-asr",
            ", ".join(missing),
        )
        return ToolCheckModel(
            ok=False,
            path=str(models_dir),
            version=model_name,
            meets_minimum=False,
            message="本机字幕组件暂不可用，请更新到最新版本后重试",
        )

    if not models_dir.is_dir():
        return ToolCheckModel(
            ok=False,
            path=str(models_dir),
            version=model_name,
            meets_minimum=False,
            message="自动字幕组件尚未下载，可在「设置 → 自动字幕」一键下载",
        )

    if not is_valid_qwen_model_dir(model_dir):
        return ToolCheckModel(
            ok=False,
            path=str(model_dir),
            version=model_name,
            meets_minimum=False,
            message="自动字幕组件尚未下载，可在「设置 → 自动字幕」一键下载",
        )

    msg = "自动字幕已就绪" if has_ort and has_vad_file else "自动字幕已就绪（基础断句模式）"

    return ToolCheckModel(
        ok=True,
        path=str(model_dir),
        version=model_name,
        meets_minimum=True,
        message=msg,
    )


class MlxQwenTranscriber:
    """Lazy-loading local MLX ``Qwen3-ASR`` transcriber with explicit unified-memory unloading."""

    def __init__(
        self,
        models_dir: Path,
        model_name: str = DEFAULT_ASR_MODEL_NAME,
        *,
        language: str = "Chinese",
    ) -> None:
        self._models_dir = models_dir
        self._model_name = model_name
        self._language = language
        self._model: Any = None

    @property
    def model_dir(self) -> Path:
        return self._models_dir / self._model_name

    @property
    def model_name(self) -> str:
        return self._model_name

    @property
    def is_loaded(self) -> bool:
        return self._model is not None

    def configure(
        self,
        *,
        models_dir: Path,
        model_name: str,
        language: str = "Chinese",
    ) -> None:
        if (
            self._models_dir != models_dir
            or self._model_name != model_name
            or self._language != language
        ):
            self.unload()
            self._models_dir = models_dir
            self._model_name = model_name
            self._language = language

    def load(self) -> None:
        if self._model is not None:
            return
        if not is_valid_qwen_model_dir(self.model_dir):
            raise SubtitleAsrError("自动字幕组件尚未下载，可在「设置 → 自动字幕」一键下载")
        try:
            stt_mod = importlib.import_module("mlx_audio.stt")
        except Exception as exc:  # noqa: BLE001
            log.warning("Failed to import mlx_audio.stt (dev: make install-asr): %s", exc)
            raise SubtitleAsrError("本机字幕组件暂不可用，请更新到最新版本后重试") from exc
        log.info("Loading local MLX Qwen3-ASR model from %s", self.model_dir)
        self._model = stt_mod.load(str(self.model_dir))

    def transcribe_pcm(self, pcm: bytes, hotwords: Sequence[str] = ()) -> str:
        if not pcm:
            return ""
        if self._model is None:
            self.load()
        np = importlib.import_module("numpy")
        n_samples = len(pcm) // SAMPLE_WIDTH
        if n_samples <= 0:
            return ""
        audio = (
            np.frombuffer(pcm[: n_samples * SAMPLE_WIDTH], dtype=np.int16).astype(np.float32)
            / 32768.0
        )
        prompt = format_qwen_system_prompt(hotwords)
        result = self._model.generate(audio, language=self._language, system_prompt=prompt)
        raw_text = str(getattr(result, "text", "") or "")
        return clean_asr_text(raw_text, hotwords)

    def unload(self) -> None:
        """Release model weights and clear MLX Metal cache to free Apple Silicon unified memory."""
        if self._model is not None:
            log.info("Unloading local MLX Qwen3-ASR model (%s) to free memory", self._model_name)
            self._model = None
            gc.collect()
            with contextlib.suppress(Exception):
                mx = importlib.import_module("mlx.core")
                mx.clear_cache()


class _FnTranscriber:
    """Adapter wrapping an injectable ``TranscribeFn`` with load/unload lifecycle tracking."""

    def __init__(self, fn: TranscribeFn) -> None:
        self._fn = fn
        self._loaded = False
        self.unload_count = 0

    @property
    def is_loaded(self) -> bool:
        return self._loaded

    def transcribe_pcm(self, pcm: bytes, hotwords: Sequence[str] = ()) -> str:
        self._loaded = True
        return clean_asr_text(self._fn(pcm, hotwords), hotwords)

    def unload(self) -> None:
        if self._loaded:
            self._loaded = False
            self.unload_count += 1


def format_srt_timestamp(ms: int) -> str:
    """Format milliseconds into SRT timestamp ``HH:MM:SS,mmm``."""
    clamped = max(0, int(ms))
    hours, rem = divmod(clamped, 3_600_000)
    minutes, rem = divmod(rem, 60_000)
    seconds, millis = divmod(rem, 1_000)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d},{millis:03d}"


def _split_chunk_evenly(text: str, max_chars: int) -> list[str]:
    """Split an unpunctuated long string into balanced chunks of at most ``max_chars``."""
    cleaned = text.strip()
    if len(cleaned) <= max_chars:
        return [cleaned] if cleaned else []

    # Try word-boundary splitting first when text contains spaces.
    if " " in cleaned:
        words = cleaned.split(" ")
        lines: list[str] = []
        buf = ""
        for word in words:
            if not word:
                continue
            if not buf:
                if len(word) <= max_chars:
                    buf = word
                else:
                    lines.extend(_split_chunk_evenly(word, max_chars))
            elif len(buf) + 1 + len(word) <= max_chars:
                buf = f"{buf} {word}"
            else:
                lines.append(buf)
                if len(word) <= max_chars:
                    buf = word
                else:
                    lines.extend(_split_chunk_evenly(word, max_chars))
                    buf = ""
        if buf:
            lines.append(buf)
        if lines and all(len(ln) <= max_chars for ln in lines):
            return lines

    parts_count = math.ceil(len(cleaned) / max_chars)
    base_len, remainder = divmod(len(cleaned), parts_count)
    out: list[str] = []
    pos = 0
    for idx in range(parts_count):
        step = base_len + (1 if idx < remainder else 0)
        piece = cleaned[pos : pos + step].strip()
        if piece:
            out.append(piece)
        pos += step
    return out


def split_long_cue(
    start_ms: int,
    end_ms: int,
    text: str,
    *,
    max_chars: int = 28,
) -> list[tuple[int, int, str]]:
    """Split a long recognized utterance into readable subtitle cues by punctuation and length."""
    cleaned = _WHITESPACE_RE.sub(" ", text.strip())
    if not cleaned:
        return []

    eff_start = max(0, int(start_ms))
    eff_end = max(eff_start + 1, int(end_ms))
    limit = max(4, int(max_chars))

    if len(cleaned) <= limit:
        return [(eff_start, eff_end, cleaned)]

    raw_clauses = [m.group(1).strip() for m in _CLAUSE_SPLIT_RE.finditer(cleaned)]
    clauses = [c for c in raw_clauses if c]
    if not clauses:
        clauses = [cleaned]

    chunks: list[str] = []
    current = ""
    for clause in clauses:
        if len(clause) > limit:
            if current:
                chunks.append(current)
                current = ""
            chunks.extend(_split_chunk_evenly(clause, limit))
            continue
        if not current:
            current = clause
        elif len(current) + len(clause) <= limit:
            current = f"{current}{clause}"
        else:
            chunks.append(current)
            current = clause
    if current:
        chunks.append(current)

    if not chunks:
        return []
    if len(chunks) == 1:
        return [(eff_start, eff_end, chunks[0])]

    total_dur = eff_end - eff_start
    weights = [max(1, len(c)) for c in chunks]
    total_weight = sum(weights)

    result: list[tuple[int, int, str]] = []
    cum_weight = 0
    prev_end = eff_start
    for idx, (chunk_text, weight) in enumerate(zip(chunks, weights, strict=True)):
        cum_weight += weight
        if idx == len(chunks) - 1:
            cue_end = eff_end
        else:
            proportional = eff_start + int(round(total_dur * (cum_weight / total_weight)))
            remaining_slots = len(chunks) - 1 - idx
            max_allowed_end = max(prev_end + 1, eff_end - remaining_slots)
            cue_end = max(prev_end + 1, min(proportional, max_allowed_end))
        cue_start = prev_end
        if cue_end <= cue_start:
            cue_end = cue_start + 1
        result.append((cue_start, cue_end, chunk_text))
        prev_end = cue_end

    return result


def render_srt(segments: Sequence[SubtitleCue]) -> str:
    """Render subtitle cues into standard UTF-8 SubRip (``.srt``) format."""
    if not segments:
        return ""
    blocks: list[str] = []
    for idx, cue in enumerate(segments, start=1):
        num = cue.index if cue.index > 0 else idx
        ts = f"{format_srt_timestamp(cue.start_ms)} --> {format_srt_timestamp(cue.end_ms)}"
        blocks.append(f"{num}\n{ts}\n{cue.text}")
    return "\n\n".join(blocks) + "\n"


def render_txt(segments: Sequence[SubtitleCue]) -> str:
    """Render subtitle cues as a plain-text transcript (one cue per line)."""
    if not segments:
        return ""
    return "\n".join(cue.text for cue in segments) + "\n"


def transcript_to_dict(transcript: SubtitleTranscript) -> dict[str, Any]:
    """Serialize ``SubtitleTranscript`` to the canonical ``.transcript.json`` dict."""
    return {
        "version": transcript.version,
        "model": transcript.model,
        "language": transcript.language,
        "hotwords": list(transcript.hotwords),
        "duration_ms": transcript.duration_ms,
        "segments": [
            {
                "index": cue.index,
                "start_ms": cue.start_ms,
                "end_ms": cue.end_ms,
                "text": cue.text,
            }
            for cue in transcript.segments
        ],
    }


def read_transcript_json(json_path: Path) -> SubtitleTranscript:
    """Parse an on-disk ``.transcript.json`` file into a ``SubtitleTranscript``."""
    raw = json.loads(json_path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise SubtitleAsrError(f"无效的字幕 JSON 结构：{json_path.name}")
    raw_segments = raw.get("segments")
    cues: list[SubtitleCue] = []
    if isinstance(raw_segments, list):
        for idx, item in enumerate(raw_segments, start=1):
            if not isinstance(item, dict):
                continue
            cues.append(
                SubtitleCue(
                    index=int(item.get("index", idx)),
                    start_ms=max(0, int(item.get("start_ms", 0))),
                    end_ms=max(0, int(item.get("end_ms", 0))),
                    text=str(item.get("text", "")),
                )
            )
    raw_hotwords = raw.get("hotwords")
    hotwords = (
        tuple(str(w) for w in raw_hotwords if isinstance(w, str))
        if isinstance(raw_hotwords, list)
        else ()
    )
    return SubtitleTranscript(
        version=int(raw.get("version", TRANSCRIPT_SCHEMA_VERSION)),
        model=str(raw.get("model", "")),
        language=str(raw.get("language", "Chinese")),
        hotwords=hotwords,
        duration_ms=max(0, int(raw.get("duration_ms", 0))),
        segments=tuple(cues),
    )


def write_subtitle_bundle_atomic(
    output_dir: Path,
    stem: str,
    transcript: SubtitleTranscript,
) -> SubtitleArtifactPaths:
    """Atomically write ``<stem>.srt``, ``<stem>.txt``, and ``<stem>.transcript.json``."""
    output_dir.mkdir(parents=True, exist_ok=True)
    srt_path = output_dir / f"{stem}.srt"
    txt_path = output_dir / f"{stem}.txt"
    json_path = output_dir / f"{stem}.transcript.json"

    srt_tmp = output_dir / f".{srt_path.name}.tmp"
    txt_tmp = output_dir / f".{txt_path.name}.tmp"
    json_tmp = output_dir / f".{json_path.name}.tmp"

    srt_content = render_srt(transcript.segments)
    txt_content = render_txt(transcript.segments)
    json_content = json.dumps(transcript_to_dict(transcript), ensure_ascii=False, indent=2) + "\n"

    try:
        srt_tmp.write_text(srt_content, encoding="utf-8")
        txt_tmp.write_text(txt_content, encoding="utf-8")
        json_tmp.write_text(json_content, encoding="utf-8")

        os.replace(srt_tmp, srt_path)
        os.replace(txt_tmp, txt_path)
        os.replace(json_tmp, json_path)
    except BaseException:
        for tmp_file in (srt_tmp, txt_tmp, json_tmp):
            with contextlib.suppress(OSError):
                tmp_file.unlink()
        raise

    return SubtitleArtifactPaths(srt_path=srt_path, txt_path=txt_path, json_path=json_path)


class SubtitleWorker:
    """Single-concurrency background ASR worker with automatic idle MLX model unloading."""

    def __init__(
        self,
        *,
        on_update: SubtitleUpdateCallback | None = None,
        unload_idle_sec: float = 15.0,
        ffmpeg_path: Path | None = None,
        transcribe_fn: TranscribeFn | None = None,
        transcriber: TranscriberProtocol | None = None,
        vad_prob_fn: ProbFn | None = None,
        max_cue_chars: int = 28,
        extract_timeout_sec: float = 300.0,
    ) -> None:
        self._on_update = on_update
        self._unload_idle_sec = max(0.05, float(unload_idle_sec))
        self._ffmpeg_path = ffmpeg_path
        self._vad_prob_fn = vad_prob_fn
        self._max_cue_chars = max(8, int(max_cue_chars))
        self._extract_timeout_sec = max(5.0, float(extract_timeout_sec))

        self._custom_transcriber: TranscriberProtocol | None = transcriber
        if self._custom_transcriber is None and transcribe_fn is not None:
            self._custom_transcriber = _FnTranscriber(transcribe_fn)
        self._mlx_transcriber: MlxQwenTranscriber | None = None

        self._queue: asyncio.Queue[SubtitleJob] = asyncio.Queue()
        self._worker_task: asyncio.Task[None] | None = None
        self._pending_keys: set[tuple[SubtitleTargetKind, str]] = set()
        self._active_key: tuple[SubtitleTargetKind, str] | None = None
        self._idle_event = asyncio.Event()
        self._idle_event.set()
        self._shutting_down = False
        self._unload_count = 0

    @property
    def unload_count(self) -> int:
        return self._unload_count

    @property
    def has_custom_transcriber(self) -> bool:
        return self._custom_transcriber is not None

    @property
    def is_model_loaded(self) -> bool:
        if self._custom_transcriber is not None:
            return self._custom_transcriber.is_loaded
        return self._mlx_transcriber is not None and self._mlx_transcriber.is_loaded

    def is_busy(self, target_kind: SubtitleTargetKind, target_id: str) -> bool:
        key = (target_kind, target_id)
        return key in self._pending_keys or key == self._active_key

    @property
    def has_active_jobs(self) -> bool:
        return (
            self._active_key is not None
            or bool(self._pending_keys)
            or not self._idle_event.is_set()
        )

    async def unload_if_idle(self) -> bool:
        """Unload resident MLX weights immediately when no subtitle jobs are active."""
        if self.has_active_jobs:
            return False
        await asyncio.to_thread(self._unload_model_sync)
        return True

    def _ensure_started(self) -> None:
        if self._worker_task is None or self._worker_task.done():
            loop = asyncio.get_running_loop()
            self._worker_task = loop.create_task(self._run_loop(), name="subtitle-asr-worker")

    def enqueue(self, job: SubtitleJob) -> bool:
        """Enqueue a subtitle job serially; returns False if the same target is already queued."""
        if self._shutting_down:
            raise SubtitleAsrError("字幕识别引擎正在关闭，无法提交新任务")
        key = (job.target_kind, job.target_id)
        if key in self._pending_keys or key == self._active_key:
            return False
        self._pending_keys.add(key)
        self._idle_event.clear()
        self._ensure_started()
        self._queue.put_nowait(job)
        return True

    def _get_transcriber_sync(self, job: SubtitleJob) -> TranscriberProtocol:
        if self._custom_transcriber is not None:
            return self._custom_transcriber
        if self._mlx_transcriber is None:
            self._mlx_transcriber = MlxQwenTranscriber(
                models_dir=job.models_dir,
                model_name=job.model_name,
                language=job.language,
            )
        else:
            self._mlx_transcriber.configure(
                models_dir=job.models_dir,
                model_name=job.model_name,
                language=job.language,
            )
        return self._mlx_transcriber

    def _unload_model_sync(self) -> None:
        was_loaded = self.is_model_loaded
        if self._custom_transcriber is not None:
            self._custom_transcriber.unload()
        if self._mlx_transcriber is not None:
            self._mlx_transcriber.unload()
        if was_loaded:
            self._unload_count += 1

    def _transcribe_pcm_sync(
        self, pcm: bytes, job: SubtitleJob
    ) -> tuple[SubtitleTranscript, SubtitleArtifactPaths]:
        total_samples = len(pcm) // SAMPLE_WIDTH
        duration_ms = int(round(total_samples * 1000 / SAMPLE_RATE)) if total_samples > 0 else 0

        vad_runner: SileroVadRunner | None = None
        prob_fn: ProbFn | None = self._vad_prob_fn
        if prob_fn is None:
            candidate_vad = SileroVadRunner(job.models_dir / SILERO_VAD_FILENAME)
            if candidate_vad.available():
                vad_runner = candidate_vad
                prob_fn = vad_runner
            else:
                prob_fn = rms_energy_prob

        try:
            spans = segment_pcm_to_spans(pcm, prob_fn=prob_fn)
        finally:
            if vad_runner is not None:
                vad_runner.close()

        transcriber = self._get_transcriber_sync(job)
        cues: list[SubtitleCue] = []
        next_idx = 1

        for span in spans:
            start_byte = max(0, (span.start_ms * BYTES_PER_MS) // SAMPLE_WIDTH * SAMPLE_WIDTH)
            end_byte = min(len(pcm), (span.end_ms * BYTES_PER_MS) // SAMPLE_WIDTH * SAMPLE_WIDTH)
            if end_byte <= start_byte:
                continue
            span_pcm = pcm[start_byte:end_byte]
            recognized = clean_asr_text(transcriber.transcribe_pcm(span_pcm, job.hotwords))
            if not recognized:
                continue
            for cue_start, cue_end, cue_text in split_long_cue(
                span.start_ms,
                span.end_ms,
                recognized,
                max_chars=self._max_cue_chars,
            ):
                cues.append(
                    SubtitleCue(
                        index=next_idx,
                        start_ms=cue_start,
                        end_ms=cue_end,
                        text=cue_text,
                    )
                )
                next_idx += 1

        transcript = SubtitleTranscript(
            version=TRANSCRIPT_SCHEMA_VERSION,
            model=job.model_name,
            language=job.language,
            hotwords=job.hotwords,
            duration_ms=duration_ms,
            segments=tuple(cues),
        )
        artifacts = write_subtitle_bundle_atomic(job.output_dir, job.output_stem, transcript)
        return transcript, artifacts

    async def _emit(self, result: SubtitleJobResult) -> None:
        if self._on_update is None:
            return
        try:
            await self._on_update(result)
        except Exception as exc:  # noqa: BLE001
            log.warning(
                "Subtitle update callback failed for %s:%s: %s",
                result.job.target_kind,
                result.job.target_id,
                exc,
            )

    async def _process_job(self, job: SubtitleJob) -> None:
        await self._emit(SubtitleJobResult(job=job, status="running"))
        try:
            pcm = await extract_audio_16k_pcm(
                job.media_paths,
                ffmpeg_path=self._ffmpeg_path,
                timeout_sec=self._extract_timeout_sec,
            )
            transcript, artifacts = await asyncio.to_thread(self._transcribe_pcm_sync, pcm, job)
        except asyncio.CancelledError:
            log.info("Subtitle job %s:%s cancelled", job.target_kind, job.target_id)
            raise
        except Exception as exc:  # noqa: BLE001
            log.warning(
                "Subtitle job %s:%s failed: %s",
                job.target_kind,
                job.target_id,
                exc,
            )
            user_err = (
                str(exc)
                if isinstance(exc, SubtitleAsrError)
                else "字幕识别失败，请点击重试"
            )
            await self._emit(SubtitleJobResult(job=job, status="failed", error=user_err))
            return

        await self._emit(
            SubtitleJobResult(
                job=job,
                status="ready",
                srt_name=artifacts.srt_path.name,
                txt_name=artifacts.txt_path.name,
                json_name=artifacts.json_path.name,
                transcript=transcript,
            )
        )

    async def _run_loop(self) -> None:
        try:
            while True:
                try:
                    if self.is_model_loaded:
                        job = await asyncio.wait_for(
                            self._queue.get(), timeout=self._unload_idle_sec
                        )
                    else:
                        job = await self._queue.get()
                except TimeoutError:
                    await asyncio.to_thread(self._unload_model_sync)
                    continue

                key = (job.target_kind, job.target_id)
                self._active_key = key
                self._pending_keys.discard(key)
                try:
                    await self._process_job(job)
                finally:
                    self._active_key = None
                    self._queue.task_done()
                    if self._queue.empty() and not self._pending_keys:
                        self._idle_event.set()
        except asyncio.CancelledError:
            await asyncio.to_thread(self._unload_model_sync)
            raise

    async def wait_idle(self, timeout_sec: float | None = None) -> None:
        """Wait until all queued and running subtitle jobs finish."""
        if timeout_sec is not None:
            await asyncio.wait_for(self._idle_event.wait(), timeout=timeout_sec)
        else:
            await self._idle_event.wait()

    async def shutdown(self, *, wait_timeout_sec: float = 5.0) -> None:
        """Gracefully stop the background worker and unload any resident MLX model weights."""
        self._shutting_down = True
        task = self._worker_task
        self._worker_task = None
        if task is not None and not task.done():
            with contextlib.suppress(TimeoutError):
                await self.wait_idle(timeout_sec=min(wait_timeout_sec, 3.0))
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        await asyncio.to_thread(self._unload_model_sync)
        self._pending_keys.clear()
        self._active_key = None
        self._idle_event.set()
