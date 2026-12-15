"""One-click local Qwen3-ASR-1.7B + Silero VAD model downloader with live progress events."""

from __future__ import annotations

import asyncio
import contextlib
import importlib
import importlib.util
import logging
import os
import shutil
import tempfile
import threading
import time
from collections.abc import Awaitable, Callable
from pathlib import Path

import httpx

from app.core.events import EventBus
from app.schemas import ws_console
from app.schemas.models import AsrModelStatusModel, ModelDownloadState
from app.services.media.subtitle_asr import (
    DEFAULT_ASR_MODEL_NAME,
    SILERO_VAD_FILENAME,
    is_valid_qwen_model_dir,
)

log = logging.getLogger("model_downloader")

# Prevent huggingface_hub Xet storage protocol from bypassing hf-mirror.com.
os.environ.setdefault("HF_HUB_DISABLE_XET", "1")

QWEN_17B_REPO = "mlx-community/Qwen3-ASR-1.7B-6bit"
QWEN_17B_DIRNAME = DEFAULT_ASR_MODEL_NAME
HF_MIRROR_ENDPOINT = "https://hf-mirror.com"
HF_OFFICIAL_ENDPOINT = "https://huggingface.co"
SILERO_VAD_MIRROR_URL = (
    "https://hf-mirror.com/onnx-community/silero-vad/resolve/main/onnx/model.onnx"
)
SILERO_VAD_OFFICIAL_URL = (
    "https://github.com/snakers4/silero-vad/raw/master/src/silero_vad/data/silero_vad.onnx"
)
SILERO_VAD_URLS: tuple[str, ...] = (
    SILERO_VAD_MIRROR_URL,
    SILERO_VAD_OFFICIAL_URL,
)

ESTIMATED_QWEN_17B_BYTES = 1_980_000_000
ESTIMATED_VAD_BYTES = 2_300_000
ESTIMATED_SIZE_GB = 1.9

ProgressCallback = Callable[[int, int], None]
VadDownloadFn = Callable[[str, Path, ProgressCallback, threading.Event], Awaitable[None]]
QwenDownloadFn = Callable[[str, Path, str, threading.Event], None]


class ModelDownloadCancelledError(RuntimeError):
    """Raised internally when an in-flight model download is cancelled by the user."""


def _default_mlx_installed() -> bool:
    return (
        importlib.util.find_spec("mlx_audio") is not None
        and importlib.util.find_spec("numpy") is not None
    )


def _is_vad_ready(models_dir: Path) -> bool:
    vad_path = models_dir / SILERO_VAD_FILENAME
    try:
        return vad_path.is_file() and vad_path.stat().st_size > 0
    except OSError:
        return False


def _is_qwen_ready(models_dir: Path) -> bool:
    return is_valid_qwen_model_dir(models_dir / QWEN_17B_DIRNAME)


def _dir_size_bytes(root: Path) -> int:
    if not root.is_dir():
        return 0
    total = 0
    for dirpath, _dirnames, filenames in os.walk(root):
        base = Path(dirpath)
        for name in filenames:
            with contextlib.suppress(OSError):
                total += (base / name).stat().st_size
    return total


def _total_models_bytes(models_dir: Path) -> int:
    total = _dir_size_bytes(models_dir / QWEN_17B_DIRNAME)
    vad_path = models_dir / SILERO_VAD_FILENAME
    with contextlib.suppress(OSError):
        if vad_path.is_file():
            total += vad_path.stat().st_size
    return total


def _remove_known_model_artifacts(models_dir: Path) -> bool:
    """Remove only LiveCut's known ASR model artifacts inside ``models_dir``.

    Never deletes ``models_dir`` itself or unrelated user files in that folder.
    """
    target_dir = models_dir.expanduser().resolve()
    if not target_dir.is_dir():
        return False

    removed_any = False
    qwen_dir = target_dir / QWEN_17B_DIRNAME
    if qwen_dir.parent == target_dir:
        if qwen_dir.is_symlink() or qwen_dir.is_file():
            qwen_dir.unlink()
            removed_any = True
        elif qwen_dir.is_dir():
            shutil.rmtree(qwen_dir)
            removed_any = True

    for filename in (SILERO_VAD_FILENAME, f"{SILERO_VAD_FILENAME}.part"):
        artifact = target_dir / filename
        if artifact.parent == target_dir and (artifact.is_symlink() or artifact.is_file()):
            artifact.unlink()
            removed_any = True

    return removed_any


def _ensure_writable_models_dir(models_dir: Path) -> Path:
    """Validate that ``models_dir`` can be created and written to without touching external dirs."""
    try:
        resolved = models_dir.expanduser().resolve()
    except (OSError, RuntimeError) as exc:
        log.warning("Invalid models_dir path %s: %s", models_dir, exc)
        raise ValueError("模型保存路径无效，请重新选择文件夹") from exc

    if resolved.exists() and not resolved.is_dir():
        raise ValueError("所选路径不是文件夹，请重新选择")

    try:
        resolved.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        log.warning("Failed creating models_dir %s: %s", resolved, exc)
        raise ValueError("无法创建模型文件夹，请检查保存路径权限") from exc

    probe_path: Path | None = None
    try:
        fd, probe_name = tempfile.mkstemp(prefix=".lsc_model_write_", dir=str(resolved))
        probe_path = Path(probe_name)
        os.close(fd)
    except OSError as exc:
        log.warning("Models dir %s is not writable: %s", resolved, exc)
        raise ValueError("所选文件夹没有写入权限，请重新选择") from exc
    finally:
        if probe_path is not None:
            with contextlib.suppress(OSError):
                probe_path.unlink()

    return resolved


async def _default_download_vad(
    url: str,
    target_path: Path,
    on_progress: ProgressCallback,
    cancel_event: threading.Event,
) -> None:
    """Stream-download ``silero_vad.onnx`` to a ``.tmp`` file and atomically replace on success.

    Preserves system proxy environment variables (``trust_env=True`` default in ``httpx``).
    """
    if cancel_event.is_set():
        raise ModelDownloadCancelledError("模型下载已取消")

    target_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target_path.with_name(f".{target_path.name}.tmp")
    downloaded = 0
    try:
        timeout = httpx.Timeout(30.0, read=60.0)
        async with (
            httpx.AsyncClient(follow_redirects=True, timeout=timeout, trust_env=True) as client,
            client.stream("GET", url) as resp,
        ):
            resp.raise_for_status()
            raw_len = resp.headers.get("content-length")
            total = int(raw_len) if raw_len and raw_len.isdigit() else 0
            with tmp_path.open("wb") as fh:
                async for chunk in resp.aiter_bytes(chunk_size=65536):
                    if cancel_event.is_set():
                        raise ModelDownloadCancelledError("模型下载已取消")
                    if not chunk:
                        continue
                    fh.write(chunk)
                    downloaded += len(chunk)
                    on_progress(downloaded, total)
        if downloaded <= 0:
            raise RuntimeError("语音断句组件下载不完整")
        if cancel_event.is_set():
            raise ModelDownloadCancelledError("模型下载已取消")
        os.replace(tmp_path, target_path)
    except BaseException:
        with contextlib.suppress(OSError):
            if tmp_path.exists():
                tmp_path.unlink()
        raise


def _default_download_qwen(
    repo_id: str,
    local_dir: Path,
    endpoint: str,
    cancel_event: threading.Event,
) -> None:
    """Download ``Qwen3-ASR-1.7B-6bit`` via ``huggingface_hub.snapshot_download`` with resume."""
    if cancel_event.is_set():
        raise ModelDownloadCancelledError("模型下载已取消")
    if endpoint == HF_MIRROR_ENDPOINT:
        os.environ["HF_HUB_DISABLE_XET"] = "1"
    else:
        os.environ.setdefault("HF_HUB_DISABLE_XET", "1")
    try:
        hf_hub = importlib.import_module("huggingface_hub")
    except Exception as exc:  # noqa: BLE001
        log.warning("Failed to import huggingface_hub (dev: make install-asr): %s", exc)
        raise RuntimeError("本机字幕组件暂不可用，请更新到最新版本后重试") from exc

    local_dir.mkdir(parents=True, exist_ok=True)
    hf_hub.snapshot_download(
        repo_id=repo_id,
        local_dir=str(local_dir),
        endpoint=endpoint,
    )
    if cancel_event.is_set():
        raise ModelDownloadCancelledError("模型下载已取消")


class AsrModelDownloader:
    """Manages one-click download, progress reporting, and cancellation of local ASR weights."""

    def __init__(
        self,
        *,
        events: EventBus | None = None,
        download_vad_fn: VadDownloadFn | None = None,
        download_qwen_fn: QwenDownloadFn | None = None,
        mlx_installed_fn: Callable[[], bool] | None = None,
        progress_poll_interval_sec: float = 0.5,
        estimated_qwen_bytes: int = ESTIMATED_QWEN_17B_BYTES,
    ) -> None:
        self._events = events
        self._download_vad_fn: VadDownloadFn = download_vad_fn or _default_download_vad
        self._download_qwen_fn: QwenDownloadFn = download_qwen_fn or _default_download_qwen
        self._mlx_installed_fn: Callable[[], bool] = mlx_installed_fn or _default_mlx_installed
        self._progress_poll_interval_sec = max(0.02, float(progress_poll_interval_sec))
        self._estimated_qwen_bytes = max(1, int(estimated_qwen_bytes))

        self._lock = asyncio.Lock()
        self._task: asyncio.Task[None] | None = None
        self._cancel_event = threading.Event()
        self._idle_event = asyncio.Event()
        self._idle_event.set()

        self._active_models_dir: Path | None = None
        self._state_models_dir: Path | None = None
        self._download_state: ModelDownloadState = "idle"
        self._stage: str = ""
        self._message: str = ""
        self._downloaded_bytes: int = 0
        self._total_bytes: int = 0
        self._percent: float = 0.0
        self._error: str | None = None

    def bind_events(self, events: EventBus) -> None:
        """Attach or replace the EventBus used to broadcast ``model_download_updated`` frames."""
        self._events = events

    @property
    def is_downloading(self) -> bool:
        return self._task is not None and not self._task.done()

    def _build_status(self, models_dir: Path) -> AsrModelStatusModel:
        resolved = models_dir.expanduser().resolve()
        qwen_ready = _is_qwen_ready(resolved)
        vad_ready = _is_vad_ready(resolved)
        mlx_installed = self._mlx_installed_fn()
        ready = mlx_installed and qwen_ready

        if self.is_downloading and self._active_models_dir is not None:
            active_dir = self._active_models_dir
            return AsrModelStatusModel(
                models_dir=str(active_dir),
                model_name=QWEN_17B_DIRNAME,
                qwen_ready=_is_qwen_ready(active_dir),
                vad_ready=_is_vad_ready(active_dir),
                mlx_installed=mlx_installed,
                ready=mlx_installed and _is_qwen_ready(active_dir),
                download_state="downloading",
                stage=self._stage,
                message=self._message,
                downloaded_bytes=self._downloaded_bytes,
                total_bytes=self._total_bytes,
                percent=self._percent,
                error=None,
                estimated_size_gb=ESTIMATED_SIZE_GB,
            )

        if qwen_ready and vad_ready:
            disk_bytes = (
                self._total_bytes
                if self._state_models_dir == resolved and self._total_bytes > 0
                else _total_models_bytes(resolved)
            )
            msg = (
                "自动字幕组件已就绪"
                if mlx_installed
                else "本机字幕组件暂不可用，请更新到最新版本后重试"
            )
            return AsrModelStatusModel(
                models_dir=str(resolved),
                model_name=QWEN_17B_DIRNAME,
                qwen_ready=True,
                vad_ready=True,
                mlx_installed=mlx_installed,
                ready=ready,
                download_state="ready",
                stage="done",
                message=msg,
                downloaded_bytes=disk_bytes,
                total_bytes=disk_bytes,
                percent=100.0,
                error=None,
                estimated_size_gb=ESTIMATED_SIZE_GB,
            )

        if self._state_models_dir == resolved and self._download_state in ("failed", "cancelled"):
            return AsrModelStatusModel(
                models_dir=str(resolved),
                model_name=QWEN_17B_DIRNAME,
                qwen_ready=qwen_ready,
                vad_ready=vad_ready,
                mlx_installed=mlx_installed,
                ready=ready,
                download_state=self._download_state,
                stage=self._stage,
                message=self._message,
                downloaded_bytes=self._downloaded_bytes,
                total_bytes=self._total_bytes,
                percent=self._percent,
                error=self._error,
                estimated_size_gb=ESTIMATED_SIZE_GB,
            )

        if qwen_ready and not vad_ready:
            msg = "自动字幕组件基本就绪，可一键补齐语音断句组件"
        else:
            msg = "自动字幕组件尚未下载，可在「设置 → 自动字幕」一键下载"

        return AsrModelStatusModel(
            models_dir=str(resolved),
            model_name=QWEN_17B_DIRNAME,
            qwen_ready=qwen_ready,
            vad_ready=vad_ready,
            mlx_installed=mlx_installed,
            ready=ready,
            download_state="idle",
            stage="",
            message=msg,
            downloaded_bytes=0,
            total_bytes=0,
            percent=0.0,
            error=None,
            estimated_size_gb=ESTIMATED_SIZE_GB,
        )

    def _emit_status(self, models_dir: Path) -> AsrModelStatusModel:
        status = self._build_status(models_dir)
        if self._events is not None:
            self._events.publish("model_download_updated", ws_console.frame_data(status))
        return status

    def get_status(self, models_dir: Path) -> AsrModelStatusModel:
        """Inspect live disk readiness and current download progress for ``models_dir``."""
        return self._build_status(models_dir)

    async def start_download(
        self,
        models_dir: Path,
        *,
        use_mirror: bool = True,
    ) -> AsrModelStatusModel:
        """Start background download of missing Silero VAD / Qwen3-ASR-1.7B weights."""
        async with self._lock:
            resolved = models_dir.expanduser().resolve()

            if self.is_downloading:
                return self._build_status(self._active_models_dir or resolved)

            qwen_ready = _is_qwen_ready(resolved)
            vad_ready = _is_vad_ready(resolved)
            if qwen_ready and vad_ready:
                disk_bytes = await asyncio.to_thread(_total_models_bytes, resolved)
                self._state_models_dir = resolved
                self._download_state = "ready"
                self._stage = "done"
                self._downloaded_bytes = disk_bytes
                self._total_bytes = disk_bytes
                self._percent = 100.0
                self._error = None
                self._message = "自动字幕组件已就绪"
                return self._build_status(resolved)

            resolved = await asyncio.to_thread(_ensure_writable_models_dir, resolved)

            need_vad = not vad_ready
            need_qwen = not qwen_ready
            cancel_event = threading.Event()
            self._cancel_event = cancel_event
            self._active_models_dir = resolved
            self._state_models_dir = resolved
            self._download_state = "downloading"
            self._stage = "downloading_vad" if need_vad else "downloading_qwen"
            self._message = (
                "正在准备下载语音断句组件…"
                if need_vad
                else "正在准备下载自动字幕组件…"
            )
            self._downloaded_bytes = 0
            self._total_bytes = (ESTIMATED_VAD_BYTES if need_vad else 0) + (
                self._estimated_qwen_bytes if need_qwen else 0
            )
            self._percent = 0.0
            self._error = None
            self._idle_event.clear()

            loop = asyncio.get_running_loop()
            self._task = loop.create_task(
                self._run_download(
                    resolved,
                    use_mirror=use_mirror,
                    cancel_event=cancel_event,
                ),
                name="asr-model-download",
            )
            return self._emit_status(resolved)

    async def _run_download(
        self,
        models_dir: Path,
        *,
        use_mirror: bool,
        cancel_event: threading.Event,
    ) -> None:
        current_task = asyncio.current_task()
        vad_path = models_dir / SILERO_VAD_FILENAME
        target_qwen_dir = models_dir / QWEN_17B_DIRNAME
        need_vad = not _is_vad_ready(models_dir)
        need_qwen = not _is_qwen_ready(models_dir)
        vad_done_bytes = 0
        if not need_vad:
            with contextlib.suppress(OSError):
                vad_done_bytes = vad_path.stat().st_size

        try:
            # Stage 1: Silero VAD ONNX
            if need_vad:
                self._stage = "downloading_vad"
                self._message = "正在下载语音断句组件…"
                self._emit_status(models_dir)
                last_emit_mono = 0.0

                def _on_vad_progress(done: int, total: int) -> None:
                    nonlocal last_emit_mono
                    if cancel_event.is_set():
                        return
                    vad_est = total if total > 0 else ESTIMATED_VAD_BYTES
                    combined_total = vad_est + (self._estimated_qwen_bytes if need_qwen else 0)
                    self._downloaded_bytes = max(0, done)
                    self._total_bytes = max(combined_total, self._downloaded_bytes)
                    self._percent = min(
                        99.0,
                        round((self._downloaded_bytes / max(1, self._total_bytes)) * 100.0, 1),
                    )
                    now = time.monotonic()
                    if now - last_emit_mono >= self._progress_poll_interval_sec:
                        last_emit_mono = now
                        self._emit_status(models_dir)

                vad_urls = (
                    (SILERO_VAD_MIRROR_URL, SILERO_VAD_OFFICIAL_URL)
                    if use_mirror
                    else (SILERO_VAD_OFFICIAL_URL, SILERO_VAD_MIRROR_URL)
                )
                last_vad_err: Exception | None = None
                for idx, url in enumerate(vad_urls):
                    if cancel_event.is_set():
                        raise ModelDownloadCancelledError("模型下载已取消")
                    try:
                        await self._download_vad_fn(url, vad_path, _on_vad_progress, cancel_event)
                        if _is_vad_ready(models_dir):
                            last_vad_err = None
                            break
                        raise RuntimeError("Silero VAD 文件下载不完整")
                    except (asyncio.CancelledError, ModelDownloadCancelledError):
                        raise
                    except Exception as exc:  # noqa: BLE001
                        last_vad_err = exc
                        log.warning("Silero VAD download failed from %s: %s", url, exc)
                        if idx + 1 < len(vad_urls):
                            self._message = "正在切换备用线路重试下载…"
                            self._emit_status(models_dir)

                if not _is_vad_ready(models_dir):
                    log.warning("Silero VAD download failed from all sources: %s", last_vad_err)
                    raise RuntimeError("自动字幕组件下载失败，请检查网络后重试")

                vad_done_bytes = vad_path.stat().st_size
                self._downloaded_bytes = vad_done_bytes
                self._total_bytes = max(
                    vad_done_bytes + (self._estimated_qwen_bytes if need_qwen else 0),
                    vad_done_bytes,
                )
                self._percent = min(
                    99.0,
                    round((self._downloaded_bytes / max(1, self._total_bytes)) * 100.0, 1),
                )
                self._emit_status(models_dir)

            # Stage 2: Qwen3-ASR-1.7B-6bit
            if need_qwen:
                if cancel_event.is_set():
                    raise ModelDownloadCancelledError("模型下载已取消")
                target_qwen_dir.mkdir(parents=True, exist_ok=True)
                endpoints: tuple[str, str] = (
                    (HF_MIRROR_ENDPOINT, HF_OFFICIAL_ENDPOINT)
                    if use_mirror
                    else (HF_OFFICIAL_ENDPOINT, HF_MIRROR_ENDPOINT)
                )
                self._stage = "downloading_qwen"
                self._message = "正在下载自动字幕组件…"
                self._emit_status(models_dir)

                async def _poll_qwen_progress() -> None:
                    while not cancel_event.is_set():
                        await asyncio.sleep(self._progress_poll_interval_sec)
                        if cancel_event.is_set():
                            break
                        qwen_bytes = await asyncio.to_thread(_dir_size_bytes, target_qwen_dir)
                        combined = vad_done_bytes + qwen_bytes
                        est_total = vad_done_bytes + self._estimated_qwen_bytes
                        self._downloaded_bytes = combined
                        self._total_bytes = max(est_total, combined)
                        self._percent = min(
                            99.0,
                            round((combined / max(1, self._total_bytes)) * 100.0, 1),
                        )
                        self._emit_status(models_dir)

                poll_task = asyncio.get_running_loop().create_task(
                    _poll_qwen_progress(), name="asr-qwen-download-poll"
                )
                last_qwen_err: Exception | None = None
                try:
                    for idx, endpoint in enumerate(endpoints):
                        if cancel_event.is_set():
                            raise ModelDownloadCancelledError("模型下载已取消")
                        if use_mirror or endpoint == HF_MIRROR_ENDPOINT:
                            os.environ["HF_HUB_DISABLE_XET"] = "1"
                        try:
                            await asyncio.to_thread(
                                self._download_qwen_fn,
                                QWEN_17B_REPO,
                                target_qwen_dir,
                                endpoint,
                                cancel_event,
                            )
                            if cancel_event.is_set():
                                raise ModelDownloadCancelledError("模型下载已取消")
                            if _is_qwen_ready(models_dir):
                                last_qwen_err = None
                                break
                            raise RuntimeError("未检测到完整的 Qwen3-ASR-1.7B 权重文件")
                        except (asyncio.CancelledError, ModelDownloadCancelledError):
                            raise
                        except Exception as exc:  # noqa: BLE001
                            last_qwen_err = exc
                            log.warning(
                                "Qwen3-ASR-1.7B download failed from %s: %s",
                                endpoint,
                                exc,
                            )
                            if idx + 1 < len(endpoints):
                                self._message = "正在切换备用线路重试下载…"
                                self._emit_status(models_dir)
                finally:
                    poll_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await poll_task

                if not _is_qwen_ready(models_dir):
                    log.warning("Qwen3-ASR download failed from all endpoints: %s", last_qwen_err)
                    raise RuntimeError("自动字幕组件下载失败，请检查网络后重试")

            if cancel_event.is_set() or self._cancel_event is not cancel_event:
                raise ModelDownloadCancelledError("模型下载已取消")

            final_bytes = await asyncio.to_thread(_total_models_bytes, models_dir)
            if cancel_event.is_set() or self._cancel_event is not cancel_event:
                raise ModelDownloadCancelledError("模型下载已取消")
            self._downloaded_bytes = final_bytes
            self._total_bytes = final_bytes
            self._percent = 100.0
            self._stage = "done"
            self._download_state = "ready"
            self._error = None
            mlx_ok = self._mlx_installed_fn()
            self._message = (
                "自动字幕组件已就绪"
                if mlx_ok
                else "本机字幕组件暂不可用，请更新到最新版本后重试"
            )
            if self._task is current_task:
                self._task = None
                self._active_models_dir = None
            self._emit_status(models_dir)
        except (asyncio.CancelledError, ModelDownloadCancelledError) as exc:
            is_current = self._cancel_event is cancel_event
            if self._task is current_task:
                self._task = None
                self._active_models_dir = None
            if is_current:
                already_cancelled = self._download_state == "cancelled"
                self._download_state = "cancelled"
                self._stage = ""
                self._message = "已取消模型下载"
                self._error = None
                if not already_cancelled:
                    self._emit_status(models_dir)
            if isinstance(exc, asyncio.CancelledError):
                raise
        except Exception as exc:  # noqa: BLE001
            is_current = self._cancel_event is cancel_event
            if self._task is current_task:
                self._task = None
                self._active_models_dir = None
            if is_current:
                if cancel_event.is_set():
                    already_cancelled = self._download_state == "cancelled"
                    self._download_state = "cancelled"
                    self._stage = ""
                    self._message = "已取消模型下载"
                    self._error = None
                    if not already_cancelled:
                        self._emit_status(models_dir)
                else:
                    log.warning("ASR model download failed: %s", exc)
                    self._download_state = "failed"
                    self._error = "自动字幕组件下载失败，请检查网络后重试"
                    self._message = self._error
                    self._emit_status(models_dir)
        finally:
            if self._task is current_task:
                self._task = None
                self._active_models_dir = None
            if not self.is_downloading:
                self._idle_event.set()

    async def cancel_download(self, models_dir: Path | None = None) -> AsrModelStatusModel:
        """Cancel any active model download and return the updated status."""
        async with self._lock:
            target_dir = (
                models_dir.expanduser().resolve()
                if models_dir is not None
                else (self._active_models_dir or self._state_models_dir or Path.cwd())
            )
            task = self._task
            if task is None or task.done():
                return self._build_status(target_dir)

            active_dir = self._active_models_dir or target_dir
            self._cancel_event.set()
            self._download_state = "cancelled"
            self._stage = ""
            self._message = "已取消模型下载"
            self._error = None
            self._task = None
            self._active_models_dir = None
            self._state_models_dir = active_dir
            task.cancel()

        with contextlib.suppress(asyncio.CancelledError, TimeoutError, Exception):
            await asyncio.wait_for(task, timeout=1.0)
        self._idle_event.set()
        return self._emit_status(active_dir)

    async def uninstall(self, models_dir: Path) -> AsrModelStatusModel:
        """Delete only known ASR model weights under ``models_dir`` and reset status."""
        async with self._lock:
            if self.is_downloading:
                raise RuntimeError("正在安装自动字幕组件，请先取消后再卸载")
            target_dir = models_dir.expanduser().resolve()
            await asyncio.to_thread(_remove_known_model_artifacts, target_dir)
            self._download_state = "idle"
            self._stage = ""
            self._downloaded_bytes = 0
            self._total_bytes = 0
            self._percent = 0.0
            self._error = None
            self._message = "已卸载自动字幕组件"
            self._state_models_dir = target_dir
            return self._emit_status(target_dir)

    async def wait_idle(self, timeout_sec: float | None = None) -> None:
        """Wait until any active download task completes or stops."""
        if timeout_sec is not None:
            await asyncio.wait_for(self._idle_event.wait(), timeout=timeout_sec)
        else:
            await self._idle_event.wait()

    async def shutdown(self) -> None:
        """Cancel and drain any active model download during application shutdown."""
        task = self._task
        self._cancel_event.set()
        self._task = None
        self._active_models_dir = None
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, TimeoutError, Exception):
                await asyncio.wait_for(task, timeout=2.0)
        self._idle_event.set()
