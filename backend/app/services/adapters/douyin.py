"""Douyin live stream full-quality discovery adapter (SPEC 4.1).

Core responsibilities:
- Pure parsing & ranking functions (testable without Chrome/network):
  * ``parse_stream_data_json``: parses Douyin ``pull_data.stream_data`` secondary JSON into
    ``StreamCandidate`` objects across all quality tiers (origin / uhd / full_hd1 / hd1 / ...).
  * ``parse_enter_response``: extracts stream candidates, anchor nickname, room title, and live
    status from ``/webcast/room/web/enter/`` responses.
  * ``rank_candidates``: strips audio-only streams (``_ao.flv``, ``only_audio=1``) and ranks by
    ``effective_pixels > fps > quality_priority > flv_over_hls > bitrate``.
- Anonymous headless Chrome scout (``profiles/scout/``, stale ``SingletonLock`` cleanup,
  ``strip_proxy_env()``, desktop UA, ``channel="chrome"``):
  * Intercepts ``/webcast/room/web/enter/``, SSR ``stream_data`` scripts, and ``.flv``/``.m3u8``
    fallback responses.
  * Sequentially probes the top 3 ranked candidates with ``ffprobe`` (locking immediately on
    the first successful ``origin`` candidate after ``ffprobe`` exits).
  * Immediately halts page ``<video>`` decoding and aborts subsequent media requests once locked.
"""

from __future__ import annotations

import asyncio
import contextlib
import ctypes
import json
import logging
import os
import re
import sys
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urljoin, urlsplit

from app.config import strip_proxy_env
from app.core.paths import detect_browser, scout_profile_dir
from app.services.adapters.base import (
    DiscoveredStream,
    IngestSource,
    LiveEndedError,
    ProtocolKind,
    StreamCandidate,
    StreamDiscoveryError,
    StreamMeta,
)
from app.services.adapters.douyin_selectors import (
    SelectorConfig,
    load_selectors,
    locate_first,
    parse_room_ref,
    resolve_room_url,
)
from app.services.media.probe import ProbeError, probe_stream

if TYPE_CHECKING:
    from playwright.async_api import BrowserContext, Page, Playwright, Response, Route

log = logging.getLogger("douyin_adapter")

QUALITY_PRIORITY: dict[str, int] = {
    "origin": 100,
    "uhd": 85,
    "full_hd1": 70,
    "hd1": 55,
    "sd1": 40,
    "sd2": 35,
    "ld": 20,
    "ao": 0,
    "sniffed": 10,
}

_RESOLUTION_RE = re.compile(r"(\d{2,5})\s*[xX*×]\s*(\d{2,5})")
_SINGLETON_PID_RE = re.compile(r"(?:^|-)(\d+)$")
_CHROME_HYGIENE_ARGS: tuple[str, ...] = (
    "--no-first-run",
    "--no-default-browser-check",
)
_DEFAULT_CHROME_UA_VERSION = "136.0.0.0"
_MEDIA_URL_EXTENSIONS: tuple[str, ...] = (".flv", ".m3u8", ".ts", ".mp4")

_STOP_VIDEO_JS = r"""
() => {
  document.querySelectorAll('video').forEach((v) => {
    try {
      v.pause();
      v.muted = true;
      v.removeAttribute('src');
      v.querySelectorAll('source').forEach((s) => s.removeAttribute('src'));
      v.load();
    } catch (_e) {}
  });
}
"""

_SSR_PROBE_JS = r"""
() => {
  const urls = [];
  const seenUrls = new Set();
  const streamDataBlobs = [];
  const addUrl = (raw) => {
    if (!raw || typeof raw !== 'string') return;
    const u = raw
      .replace(/\\u0026/gi, '&')
      .replace(/\\\//g, '/')
      .replace(/^http:\/\//i, 'https://')
      .trim();
    if (!u.startsWith('http://') && !u.startsWith('https://')) return;
    if (seenUrls.has(u)) return;
    seenUrls.add(u);
    urls.push(u);
  };

  document.querySelectorAll('video, video source').forEach((el) => {
    addUrl(el.getAttribute('src') || el.currentSrc || el.src || '');
  });

  try {
    performance.getEntriesByType('resource').forEach((e) => {
      if (e && e.name && /\.(flv|m3u8)(\?|$)/i.test(e.name)) addUrl(e.name);
    });
  } catch (_e) {}

  try {
    const urlRe = /https?:\\?\/\\?\/[^"'\s<>\\]+?\.(?:flv|m3u8)(?:[^"'\s<>\\]*)?/gi;
    const streamDataRe = /"stream_data"\s*:\s*"((?:\\.|[^"\\])+)"/g;
    document.querySelectorAll('script').forEach((s) => {
      const txt = s.textContent || '';
      if (!txt) return;
      if (txt.includes('.flv') || txt.includes('.m3u8')) {
        const matches = txt.match(urlRe);
        if (matches) matches.forEach(addUrl);
      }
      if (txt.includes('stream_data')) {
        let m;
        while ((m = streamDataRe.exec(txt)) !== null) {
          if (m[1] && m[1].length > 20) {
            streamDataBlobs.push(m[1]);
          }
        }
      }
    });
  } catch (_e) {}

  return {
    urls,
    streamDataBlobs,
    ua: navigator.userAgent || '',
    title: document.title || '',
  };
}
"""


def quality_rank(quality_key: str) -> int:
    """Return numeric priority for a Douyin quality key (higher is better)."""
    key = quality_key.strip().lower()
    return QUALITY_PRIORITY.get(key, 15)


def is_audio_only_url(url: str) -> bool:
    """Return True if ``url`` is a Douyin audio-only fallback stream."""
    cleaned = url.strip()
    if not cleaned:
        return True
    parts = urlsplit(cleaned)
    path = parts.path.lower()
    query = parts.query.lower()
    if path.endswith(("_ao.flv", "_ao.m3u8", "_ao")):
        return True
    return "only_audio=1" in query or "only_audio=true" in query


def classify_stream_url(url: str, content_type: str = "") -> ProtocolKind | None:
    """Classify a candidate HTTP(S) URL / content-type as FLV or HLS live stream."""
    cleaned = url.strip()
    if not cleaned.lower().startswith(("http://", "https://")):
        return None
    if is_audio_only_url(cleaned):
        return None
    parts = urlsplit(cleaned)
    path = parts.path.lower()
    ctype = content_type.lower()
    if path.endswith(".flv") or "video/x-flv" in ctype or "flv-application" in ctype:
        return "flv"
    if (
        path.endswith(".m3u8")
        or "application/vnd.apple.mpegurl" in ctype
        or "application/x-mpegurl" in ctype
    ):
        return "hls"
    return None


def parse_resolution_str(raw: Any) -> tuple[int | None, int | None]:
    """Parse ``'1080x1920'`` / ``'1920*1080'`` into ``(width, height)``."""
    if not isinstance(raw, str):
        return None, None
    match = _RESOLUTION_RE.search(raw)
    if not match:
        return None, None
    w = int(match.group(1))
    h = int(match.group(2))
    if w <= 0 or h <= 0:
        return None, None
    return w, h


def _safe_positive_int(val: Any) -> int | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        num = int(float(str(val).strip()))
        return num if num > 0 else None
    except (TypeError, ValueError):
        return None


def _safe_positive_float(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        num = float(str(val).strip())
        return num if num > 0 else None
    except (TypeError, ValueError):
        return None


def parse_sdk_params(raw: Any) -> dict[str, Any]:
    """Decode Douyin's ``sdk_params`` (JSON string or dict) into normalized hints."""
    obj: Mapping[str, Any] | None = None
    if isinstance(raw, Mapping):
        obj = raw
    elif isinstance(raw, str) and raw.strip():
        with contextlib.suppress(json.JSONDecodeError):
            loaded = json.loads(raw)
            if isinstance(loaded, Mapping):
                obj = loaded
    if obj is None:
        return {}

    width, height = parse_resolution_str(
        obj.get("resolution") or obj.get("Resolution") or obj.get("video_resolution")
    )
    if width is None:
        width = _safe_positive_int(obj.get("width") or obj.get("Width"))
    if height is None:
        height = _safe_positive_int(obj.get("height") or obj.get("Height"))

    bitrate = _safe_positive_int(
        obj.get("VBitrate")
        or obj.get("vbitrate")
        or obj.get("v_bitrate")
        or obj.get("bitrate")
        or obj.get("Bitrate")
    )
    fps = _safe_positive_float(
        obj.get("fps") or obj.get("FPS") or obj.get("framerate") or obj.get("v_fps")
    )
    vcodec_raw = obj.get("vcodec") or obj.get("VCodec") or obj.get("video_codec")
    vcodec = str(vcodec_raw).strip().lower() if vcodec_raw else None

    return {
        "width": width,
        "height": height,
        "bitrate": bitrate,
        "fps": fps,
        "vcodec": vcodec,
    }


def _normalize_url(raw: Any) -> str:
    if not isinstance(raw, str):
        return ""
    cleaned = raw.replace("\\u0026", "&").replace("\\/", "/").strip()
    if cleaned.startswith("http://") or cleaned.startswith("https://"):
        return cleaned
    return ""


def parse_stream_data_json(
    raw: str | Mapping[str, Any],
    *,
    headers: Mapping[str, str] | None = None,
) -> list[StreamCandidate]:
    """Parse Douyin ``stream_data`` secondary JSON into ``StreamCandidate`` entries."""
    parsed: Any = raw
    for _ in range(2):
        if isinstance(parsed, str):
            text = parsed.strip()
            if not text:
                return []
            try:
                parsed = json.loads(text)
            except json.JSONDecodeError:
                # Handle escaped JSON string extracted directly from SSR script regex
                try:
                    unescaped = json.loads(f'"{text}"')
                    parsed = json.loads(unescaped)
                except json.JSONDecodeError:
                    return []
        else:
            break

    if not isinstance(parsed, Mapping):
        return []

    tiers = parsed.get("data")
    if not isinstance(tiers, Mapping):
        tiers = parsed

    hdrs = dict(headers) if headers else {}
    candidates: list[StreamCandidate] = []
    seen_urls: set[str] = set()

    for raw_key, tier_val in tiers.items():
        if not isinstance(tier_val, Mapping):
            continue
        q_key = str(raw_key).strip().lower()
        if q_key == "ao":
            continue
        main = tier_val.get("main")
        if not isinstance(main, Mapping):
            continue

        hints = parse_sdk_params(main.get("sdk_params"))
        proto_map: tuple[tuple[ProtocolKind, Any], ...] = (
            ("flv", main.get("flv")),
            ("hls", main.get("hls")),
        )
        for proto, raw_url in proto_map:
            url = _normalize_url(raw_url)
            if not url or url in seen_urls or is_audio_only_url(url):
                continue
            seen_urls.add(url)
            candidates.append(
                StreamCandidate(
                    url=url,
                    protocol=proto,
                    quality_key=q_key or "sniffed",
                    declared_width=hints.get("width"),
                    declared_height=hints.get("height"),
                    declared_fps=hints.get("fps"),
                    declared_bitrate=hints.get("bitrate"),
                    vcodec_hint=hints.get("vcodec"),
                    headers=dict(hdrs),
                )
            )
    return candidates


@dataclass(frozen=True)
class EnterParseResult:
    """Structured result parsed from Douyin ``/webcast/room/web/enter/``."""

    candidates: list[StreamCandidate] = field(default_factory=list)
    room_title: str = ""
    anchor_name: str = ""
    room_id: str = ""
    live_status: int | None = None


def parse_enter_response(
    payload: str | Mapping[str, Any],
    *,
    headers: Mapping[str, str] | None = None,
) -> EnterParseResult:
    """Extract all stream candidates and room metadata from ``/webcast/room/web/enter/``."""
    obj: Any = payload
    if isinstance(obj, str):
        try:
            obj = json.loads(obj)
        except json.JSONDecodeError:
            return EnterParseResult()
    if not isinstance(obj, Mapping):
        return EnterParseResult()

    data = obj.get("data")
    if not isinstance(data, Mapping):
        data = obj

    room_obj: Mapping[str, Any] | None = None
    data_list = data.get("data")
    if isinstance(data_list, list) and data_list and isinstance(data_list[0], Mapping):
        room_obj = data_list[0]
    elif isinstance(data.get("room"), Mapping):
        room_obj = data["room"]
    elif "stream_url" in data:
        room_obj = data

    if room_obj is None:
        return EnterParseResult()

    room_title = str(room_obj.get("title") or "").strip()
    anchor_name = ""
    owner = room_obj.get("owner")
    if isinstance(owner, Mapping):
        anchor_name = str(owner.get("nickname") or "").strip()
    if not anchor_name:
        user = data.get("user")
        if isinstance(user, Mapping):
            anchor_name = str(user.get("nickname") or "").strip()

    room_id = str(
        room_obj.get("web_rid")
        or data.get("web_rid")
        or room_obj.get("id_str")
        or room_obj.get("id")
        or ""
    ).strip()

    raw_status = room_obj.get("status")
    live_status = int(raw_status) if isinstance(raw_status, int) else None

    hdrs = dict(headers) if headers else {}
    candidates: list[StreamCandidate] = []
    seen_urls: set[str] = set()

    stream_url = room_obj.get("stream_url")
    if isinstance(stream_url, Mapping):
        sdk_data = stream_url.get("live_core_sdk_data")
        if isinstance(sdk_data, Mapping):
            pull_data = sdk_data.get("pull_data")
            if isinstance(pull_data, Mapping) and pull_data.get("stream_data"):
                for cand in parse_stream_data_json(pull_data["stream_data"], headers=hdrs):
                    if cand.url not in seen_urls:
                        seen_urls.add(cand.url)
                        candidates.append(cand)

        # Fallback pull maps (flv_pull_url / hls_pull_url_map) if not already in stream_data
        for map_key, proto in (
            ("flv_pull_url", "flv"),
            ("hls_pull_url_map", "hls"),
        ):
            pull_map = stream_url.get(map_key)
            if not isinstance(pull_map, Mapping):
                continue
            for q_raw, raw_u in pull_map.items():
                url = _normalize_url(raw_u)
                if not url or url in seen_urls or is_audio_only_url(url):
                    continue
                q_key = str(q_raw).strip().lower()
                if q_key == "ao":
                    continue
                seen_urls.add(url)
                candidates.append(
                    StreamCandidate(
                        url=url,
                        protocol="flv" if proto == "flv" else "hls",
                        quality_key=q_key,
                        headers=dict(hdrs),
                    )
                )

    return EnterParseResult(
        candidates=candidates,
        room_title=room_title,
        anchor_name=anchor_name,
        room_id=room_id,
        live_status=live_status,
    )


def _candidate_sort_key(c: StreamCandidate) -> tuple[int, float, int, int, int]:
    pixels = (
        c.declared_width * c.declared_height
        if (
            c.declared_width
            and c.declared_height
            and c.declared_width > 0
            and c.declared_height > 0
        )
        else 0
    )
    fps = float(c.declared_fps) if (c.declared_fps and c.declared_fps > 0) else 0.0
    q_rank = quality_rank(c.quality_key)
    proto_rank = 1 if c.protocol == "flv" else 0
    bitrate = int(c.declared_bitrate) if (c.declared_bitrate and c.declared_bitrate > 0) else 0
    return (pixels, fps, q_rank, proto_rank, bitrate)


def rank_candidates(candidates: Sequence[StreamCandidate]) -> list[StreamCandidate]:
    """Filter audio-only/invalid URLs, deduplicate, and rank best-quality first (PRD 3.1).

    Order (descending):
    1. Effective pixels (``declared_width * declared_height``)
    2. Frame rate (``declared_fps``)
    3. Quality tier priority (``origin > uhd > full_hd1 > hd1 > sd1 > ld > sniffed``)
    4. Protocol preference (``flv > hls``)
    5. Declared bitrate
    """
    best_by_url: dict[str, StreamCandidate] = {}
    for cand in candidates:
        url = cand.url.strip()
        if not url.lower().startswith(("http://", "https://")):
            continue
        if is_audio_only_url(url):
            continue
        if cand.quality_key.strip().lower() == "ao":
            continue
        prev = best_by_url.get(url)
        if prev is None or _candidate_sort_key(cand) > _candidate_sort_key(prev):
            best_by_url[url] = cand

    ranked = list(best_by_url.values())
    ranked.sort(key=_candidate_sort_key, reverse=True)
    return ranked


def _meta_sort_key(meta: StreamMeta) -> tuple[int, float, int, int, int]:
    pixels = meta.display_width * meta.display_height
    q_rank = quality_rank(meta.quality_label)
    proto_rank = 1 if meta.protocol == "flv" else 0
    return (pixels, meta.fps, q_rank, proto_rank, meta.bitrate_bps)


# --- Anonymous Headless Chrome Profile & SingletonLock Helpers ---


def parse_singleton_lock_pid(lock_path: Path) -> int | None:
    """Extract the PID stored in Chromium's ``SingletonLock`` symlink or file."""
    if not os.path.lexists(lock_path):
        return None
    raw = ""
    try:
        if lock_path.is_symlink():
            raw = os.readlink(lock_path)
        elif lock_path.is_file():
            raw = lock_path.read_text(encoding="utf-8", errors="ignore").strip()[:256]
    except OSError:
        return None
    match = _SINGLETON_PID_RE.search(raw.strip())
    if not match:
        return None
    try:
        return int(match.group(1))
    except ValueError:
        return None


def pid_is_alive(pid: int) -> bool:
    """Return True if process ``pid`` is currently running (without sending a fatal signal)."""
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
            handle = kernel32.OpenProcess(0x1000, False, pid)
            if not handle:
                return False
            kernel32.CloseHandle(handle)
            return True
        except Exception:  # noqa: BLE001
            return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def cleanup_stale_singleton_lock(profile_dir: Path | str) -> bool:
    """Remove Chromium's ``SingletonLock`` ONLY when its referenced PID is dead."""
    norm = Path(profile_dir).expanduser().resolve()
    lock_path = norm / "SingletonLock"
    if not os.path.lexists(lock_path):
        return False
    pid = parse_singleton_lock_pid(lock_path)
    if pid is None or pid_is_alive(pid):
        return False
    for name in ("SingletonLock", "SingletonCookie", "SingletonSocket"):
        candidate = norm / name
        if os.path.lexists(candidate):
            with contextlib.suppress(OSError):
                candidate.unlink()
    log.info("Removed stale SingletonLock for %s (dead PID %s)", norm, pid)
    return True


def build_desktop_user_agent(platform_name: str | None = None) -> str:
    """Return a standard desktop Chrome User-Agent without ``HeadlessChrome``."""
    plat = (platform_name or sys.platform).lower()
    if plat == "darwin":
        os_token = "Macintosh; Intel Mac OS X 10_15_7"
    elif plat.startswith("win"):
        os_token = "Windows NT 10.0; Win64; x64"
    else:
        os_token = "X11; Linux x86_64"
    return (
        f"Mozilla/5.0 ({os_token}) AppleWebKit/537.36 (KHTML, like Gecko) "
        f"Chrome/{_DEFAULT_CHROME_UA_VERSION} Safari/537.36"
    )


def build_chrome_launch_options(
    profile_dir: Path,
    *,
    headless: bool = True,
    channel: str | None = "chrome",
    executable_path: Path | str | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Build Playwright ``launch_persistent_context`` options with proxy env stripped."""
    opts: dict[str, Any] = {
        "user_data_dir": str(profile_dir.expanduser().resolve()),
        "headless": headless,
        "env": strip_proxy_env(env),
        "args": list(_CHROME_HYGIENE_ARGS),
    }
    if headless:
        opts["user_agent"] = build_desktop_user_agent()
    env_chrome = os.environ.get("LIVE_CUT_CHROME_PATH", "").strip()
    if env_chrome and Path(env_chrome).expanduser().is_file():
        opts["executable_path"] = str(Path(env_chrome).expanduser())
    elif executable_path is not None:
        opts["executable_path"] = str(Path(executable_path).expanduser())
    elif channel:
        opts["channel"] = channel
    return opts


def _is_media_request(resource_type: str, url: str) -> bool:
    if resource_type.lower() == "media":
        return True
    path = urlsplit(url).path.lower()
    return path.endswith(_MEDIA_URL_EXTENSIONS)


ProbeFn = Callable[..., Awaitable[StreamMeta]]


class DouyinAdapter:
    """Douyin anonymous headless Chrome scout + max-resolution ffprobe selector (SPEC 4.1)."""

    platform: str = "douyin"

    def __init__(
        self,
        *,
        data_root: Path | None = None,
        channel: str | None = "chrome",
        probe_fn: ProbeFn = probe_stream,
        capture_timeout_sec: float = 15.0,
        ffprobe_timeout_sec: float = 4.0,
        max_probe_candidates: int = 3,
    ) -> None:
        self._data_root = data_root
        self._profile_dir = scout_profile_dir(data_root)
        self._channel = channel
        self._probe_fn = probe_fn
        self._capture_timeout_sec = max(1.0, capture_timeout_sec)
        self._ffprobe_timeout_sec = max(1.0, ffprobe_timeout_sec)
        self._max_probe_candidates = max(1, max_probe_candidates)

        self._pw: Playwright | None = None
        self._context: BrowserContext | None = None
        self._page: Page | None = None
        self._suppress_page_media = False

        self._candidates: list[StreamCandidate] = []
        self._enter_received = asyncio.Event()
        self._any_stream_received = asyncio.Event()
        self._response_tasks: set[asyncio.Task[Any]] = set()
        self._enter_title: str = ""
        self._enter_anchor: str = ""
        self._enter_room_id: str = ""
        self._enter_live_status: int | None = None

    def _selectors(self) -> SelectorConfig:
        return load_selectors(self._data_root)

    def _reset_capture_state(self) -> None:
        self._candidates.clear()
        self._enter_received.clear()
        self._any_stream_received.clear()
        self._enter_title = ""
        self._enter_anchor = ""
        self._enter_room_id = ""
        self._enter_live_status = None
        self._suppress_page_media = False

    def _extract_forward_headers(self, response: Response) -> dict[str, str]:
        forwarded: dict[str, str] = {}
        with contextlib.suppress(Exception):
            req_headers = response.request.headers
            for key in ("user-agent", "referer", "cookie", "origin"):
                val = req_headers.get(key)
                if val:
                    forwarded[key.title()] = val
        return forwarded

    def _on_response(self, response: Response) -> None:
        url = ""
        with contextlib.suppress(Exception):
            url = response.url
        if not url:
            return

        if "/webcast/room/web/enter" in url:
            task = asyncio.get_running_loop().create_task(self._handle_enter_response(response))
            self._response_tasks.add(task)
            task.add_done_callback(self._response_tasks.discard)
            return

        if self._suppress_page_media:
            return

        with contextlib.suppress(Exception):
            status = response.status
            if status < 200 or status >= 400:
                return
            ctype = response.headers.get("content-type", "")
            proto = classify_stream_url(url, ctype)
            if proto is None:
                return
            hdrs = self._extract_forward_headers(response)
            self._candidates.append(
                StreamCandidate(
                    url=url,
                    protocol=proto,
                    quality_key="sniffed",
                    headers=hdrs,
                )
            )
            self._any_stream_received.set()

    async def _handle_enter_response(self, response: Response) -> None:
        try:
            if response.status < 200 or response.status >= 400:
                return
            body = await response.text()
            hdrs = self._extract_forward_headers(response)
            if "Referer" not in hdrs:
                hdrs["Referer"] = "https://live.douyin.com/"
            if "Origin" not in hdrs:
                hdrs["Origin"] = "https://live.douyin.com"
            parsed = parse_enter_response(body, headers=hdrs)
            if parsed.room_title:
                self._enter_title = parsed.room_title
            if parsed.anchor_name:
                self._enter_anchor = parsed.anchor_name
            if parsed.room_id:
                self._enter_room_id = parsed.room_id
            if parsed.live_status is not None:
                self._enter_live_status = parsed.live_status
            if parsed.candidates:
                self._candidates.extend(parsed.candidates)
                self._any_stream_received.set()
            self._enter_received.set()
        except Exception as exc:  # noqa: BLE001
            log.debug("Failed to parse /webcast/room/web/enter/ response: %s", exc)

    async def _close_context_only(self) -> None:
        """Close the current browser context (keeping Playwright) and clear stale locks."""
        for task in list(self._response_tasks):
            if not task.done():
                task.cancel()
        for task in list(self._response_tasks):
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        self._response_tasks.clear()

        ctx = self._context
        self._context = None
        self._page = None
        if ctx is not None:
            with contextlib.suppress(Exception):
                await ctx.close()
        cleanup_stale_singleton_lock(self._profile_dir)

    async def _ensure_browser(self, *, force_restart: bool = False) -> Page:
        if force_restart:
            await self._close_context_only()
        elif self._page is not None and self._context is not None:
            page_alive = False
            with contextlib.suppress(Exception):
                page_alive = not self._page.is_closed()
            if page_alive:
                # Close any stray extra pages that might have been opened by popups
                with contextlib.suppress(Exception):
                    for extra in list(self._context.pages):
                        if extra is not self._page and not extra.is_closed():
                            await extra.close()
                return self._page
            await self._close_context_only()

        detected = detect_browser(self._data_root)
        if detected is None:
            raise StreamDiscoveryError(
                "未检测到可用浏览器，请先在引导页一键安装直播间读取组件"
            )

        from playwright.async_api import async_playwright

        self._profile_dir.mkdir(parents=True, exist_ok=True)
        cleanup_stale_singleton_lock(self._profile_dir)

        if self._pw is None:
            self._pw = await async_playwright().start()

        if detected.channel:
            opts = build_chrome_launch_options(
                self._profile_dir,
                headless=True,
                channel=detected.channel,
            )
        else:
            opts = build_chrome_launch_options(
                self._profile_dir,
                headless=True,
                channel=None,
                executable_path=str(detected.path),
            )
        context = await self._pw.chromium.launch_persistent_context(**opts)

        async def _route_handler(route: Route) -> None:
            req = route.request
            if self._suppress_page_media and _is_media_request(req.resource_type, req.url):
                with contextlib.suppress(Exception):
                    await route.abort()
                return
            with contextlib.suppress(Exception):
                await route.continue_()

        for pattern in ("**/*.flv*", "**/*.m3u8*", "**/*.ts*", "**/*.mp4*"):
            await context.route(pattern, _route_handler)

        page = context.pages[0] if context.pages else await context.new_page()
        page.on("response", self._on_response)
        self._context = context
        self._page = page
        return page

    async def _probe_ssr_fallback(self, page: Page, fallback_url: str) -> None:
        try:
            probed = await page.evaluate(_SSR_PROBE_JS)
        except Exception:  # noqa: BLE001
            return
        if not isinstance(probed, dict):
            return

        base_url = page.url or fallback_url
        headers: dict[str, str] = {}
        if base_url.startswith(("http://", "https://")):
            p = urlsplit(base_url)
            origin = f"{p.scheme}://{p.netloc}"
            headers["Referer"] = f"{origin}/"
            headers["Origin"] = origin
        ua = str(probed.get("ua") or "").strip()
        if ua:
            headers["User-Agent"] = ua

        for blob in probed.get("streamDataBlobs") or []:
            if isinstance(blob, str):
                for cand in parse_stream_data_json(blob, headers=headers):
                    self._candidates.append(cand)
                    self._any_stream_received.set()

        for raw_u in probed.get("urls") or []:
            resolved = urljoin(base_url, str(raw_u))
            proto = classify_stream_url(resolved)
            if proto is not None:
                self._candidates.append(
                    StreamCandidate(
                        url=resolved,
                        protocol=proto,
                        quality_key="sniffed",
                        headers=dict(headers),
                    )
                )
                self._any_stream_received.set()

    async def _extract_room_title(self, page: Page, fallback_title: str) -> str:
        if self._enter_anchor and self._enter_title:
            return f"{self._enter_anchor} - {self._enter_title}"
        if self._enter_anchor:
            return self._enter_anchor
        if self._enter_title:
            return self._enter_title

        sel = self._selectors()
        title_loc, _ = await locate_first(page, sel.candidates("room_title"), timeout_ms=1200)
        if title_loc is not None:
            with contextlib.suppress(Exception):
                txt = str(await title_loc.inner_text(timeout=500)).strip()
                if txt:
                    return txt
        with contextlib.suppress(Exception):
            doc_title = (await page.title()).strip()
            for suffix in ("的抖音直播间 - 抖音直播", " - 抖音直播", "-抖音直播"):
                if doc_title.endswith(suffix):
                    doc_title = doc_title[: -len(suffix)].strip()
            if doc_title and "抖音" not in doc_title:
                return doc_title
        return fallback_title

    async def _suppress_video(self, page: Page) -> None:
        self._suppress_page_media = True
        with contextlib.suppress(Exception):
            await page.evaluate(_STOP_VIDEO_JS)

    async def _select_best_probed(
        self,
        ranked: Sequence[StreamCandidate],
    ) -> StreamMeta | None:
        """Sequentially ffprobe top N candidates; lock immediately if first origin succeeds."""
        best_meta: StreamMeta | None = None
        for cand in ranked[: self._max_probe_candidates]:
            try:
                meta = await self._probe_fn(
                    cand.url,
                    headers=cand.headers,
                    timeout_sec=self._ffprobe_timeout_sec,
                    quality_label=cand.quality_key.upper(),
                    protocol=cand.protocol,
                )
            except (ProbeError, Exception) as exc:  # noqa: BLE001
                log.debug(
                    "ffprobe failed for candidate quality=%s proto=%s: %s",
                    cand.quality_key,
                    cand.protocol,
                    exc,
                )
                continue

            if cand.quality_key.strip().lower() == "origin":
                return meta
            if best_meta is None or _meta_sort_key(meta) > _meta_sort_key(best_meta):
                best_meta = meta
        return best_meta

    async def discover(self, room_ref: str) -> DiscoveredStream:
        """Open Douyin room in headless Chrome, parse all tiers, ffprobe & lock max quality."""
        parsed_id, hint_name = parse_room_ref(room_ref)
        if not parsed_id:
            raise StreamDiscoveryError("请输入有效的抖音直播间链接或房间号")

        room_url = resolve_room_url(room_ref)
        self._reset_capture_state()
        page = await self._ensure_browser()

        try:
            with contextlib.suppress(Exception):
                await page.goto("about:blank", wait_until="commit", timeout=3000)
            await page.goto(room_url, wait_until="domcontentloaded", timeout=25000)
        except Exception as first_exc:  # noqa: BLE001
            log.warning(
                "Douyin page navigation failed (%s); restarting anonymous scout context once",
                first_exc,
            )
            self._reset_capture_state()
            page = await self._ensure_browser(force_restart=True)
            try:
                await page.goto(room_url, wait_until="domcontentloaded", timeout=25000)
            except Exception as exc:  # noqa: BLE001
                log.warning("Douyin page navigation failed after retry (%s): %s", room_url, exc)
                raise StreamDiscoveryError("打开抖音直播间页面失败，请检查网络后重试") from exc

        # Wait for /webcast/room/web/enter/ first (gives full multi-tier stream_data)
        deadline = asyncio.get_running_loop().time() + self._capture_timeout_sec
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(
                self._enter_received.wait(),
                timeout=min(4.0, self._capture_timeout_sec),
            )

        # Drain any in-flight enter response parsers
        if self._response_tasks:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(
                    asyncio.gather(*tuple(self._response_tasks), return_exceptions=True),
                    timeout=2.0,
                )

        # Always also inspect SSR scripts / performance entries to collect any additional tiers
        await self._probe_ssr_fallback(page, room_url)

        # If still no candidates, wait until deadline for sniffed FLV/HLS
        while not self._candidates:
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                break
            if await self.check_live_ended():
                break
            try:
                await asyncio.wait_for(
                    self._any_stream_received.wait(), timeout=min(0.8, remaining)
                )
            except TimeoutError:
                await self._probe_ssr_fallback(page, room_url)

        # Check live ended state when no streams found (status == 4 means ended on Douyin)
        if not self._candidates:
            if self._enter_live_status == 4 or await self.check_live_ended():
                raise LiveEndedError("该抖音直播间未开播或已下播")
            raise StreamDiscoveryError(
                "没能打开这个直播间，请确认链接或房间号正确且主播正在直播"
            )

        ranked = rank_candidates(self._candidates)
        if not ranked:
            raise StreamDiscoveryError("暂时没有检测到这个直播间的视频画面，请确认主播正在直播")

        # Stop page <video> decoding BEFORE ffprobe/ingest to avoid concurrent CDN pull 403s
        await self._suppress_video(page)

        locked_meta = await self._select_best_probed(ranked)
        if locked_meta is None:
            if self._enter_live_status == 4 or await self.check_live_ended():
                raise LiveEndedError("该抖音直播间已下播")
            raise StreamDiscoveryError(
                "暂时拿不到这个直播间的画面，可能是链接已过期或访问暂时受限，"
                "请重新复制链接或稍后再试"
            )

        canonical_id = parsed_id
        if canonical_id.startswith(("http://", "https://")) and page.url:
            resolved_id, _ = parse_room_ref(page.url)
            if resolved_id and not resolved_id.startswith(("http://", "https://")):
                canonical_id = resolved_id
        if canonical_id.startswith(("http://", "https://")) and self._enter_room_id:
            canonical_id = self._enter_room_id

        fallback_title = hint_name or canonical_id
        room_title = await self._extract_room_title(page, fallback_title)

        source = IngestSource(
            kind="url",
            url=locked_meta.stream_url,
            headers=dict(locked_meta.headers),
        )
        return DiscoveredStream(
            platform="douyin",
            room_id=canonical_id,
            room_ref=room_ref.strip(),
            room_title=room_title,
            anchor_name=self._enter_anchor.strip(),
            meta=locked_meta,
            source=source,
            candidates_count=len(ranked),
            live_ended=False,
        )

    async def refresh(self, room_ref: str) -> DiscoveredStream:
        """Re-enter the Douyin room to fetch fresh highest-quality stream URLs after drop."""
        return await self.discover(room_ref)

    async def check_live_ended(self) -> bool:
        """Check whether the active page displays any configured ``live_ended_marker``."""
        page = self._page
        if page is None:
            return False
        try:
            sel = self._selectors()
            loc, _ = await locate_first(
                page, sel.candidates("live_ended_marker"), timeout_ms=0, require_visible=True
            )
            return loc is not None
        except Exception:  # noqa: BLE001
            return False

    async def close(self) -> None:
        """Close the anonymous scout Chrome context and stop Playwright."""
        for task in list(self._response_tasks):
            if not task.done():
                task.cancel()
        for task in list(self._response_tasks):
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        self._response_tasks.clear()

        ctx = self._context
        self._context = None
        self._page = None
        if ctx is not None:
            with contextlib.suppress(Exception):
                await ctx.close()

        pw = self._pw
        self._pw = None
        if pw is not None:
            with contextlib.suppress(Exception):
                await pw.stop()
