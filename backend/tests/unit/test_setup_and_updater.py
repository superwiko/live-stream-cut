"""Unit tests for M4-A: 3-tier browser detection, Chromium installer, setup gate, updater, SPA."""

from __future__ import annotations

import asyncio
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import AppConfig
from app.core.events import EventBus
from app.core.paths import (
    DetectedBrowser,
    browsers_dir,
    bundled_bin_dir,
    bundled_frontend_dist_dir,
    detect_browser,
    detect_ffmpeg,
    detect_ffprobe,
    ensure_data_dirs,
)
from app.db.database import DatabaseManager
from app.main import create_app
from app.repositories import params_repo
from app.services.adapters.base import StreamDiscoveryError
from app.services.adapters.douyin import DouyinAdapter, build_chrome_launch_options
from app.services.media.browser_installer import (
    BrowserInstaller,
    ProgressCallback,
    extract_progress_percent,
    resolve_playwright_driver_cmd,
)
from app.services.media.probe import FFmpegVersionInfo
from app.services.updater import (
    HttpJsonResult,
    check_github_release,
    parse_semver,
    select_macos_dmg_asset,
)


def _touch_exec(path: Path, content: bytes = b"#!/bin/sh\nexit 0\n") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return path


def _create_fake_chromium(data_root: Path, rev: str = "1208", *, legacy_app: bool = False) -> Path:
    if legacy_app:
        binary = (
            browsers_dir(data_root)
            / f"chromium-{rev}"
            / "chrome-mac"
            / "Chromium.app"
            / "Contents"
            / "MacOS"
            / "Chromium"
        )
    else:
        binary = (
            browsers_dir(data_root)
            / f"chromium-{rev}"
            / "chrome-mac-arm64"
            / "Google Chrome for Testing.app"
            / "Contents"
            / "MacOS"
            / "Google Chrome for Testing"
        )
    return _touch_exec(binary)


# --- 1. Bundled binary & frontend dist path detection ---


def test_bundled_bin_dir_and_ffmpeg_precedence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bundled = tmp_path / "bundled_bin"
    b_ffmpeg = _touch_exec(bundled / "ffmpeg")
    b_ffprobe = _touch_exec(bundled / "ffprobe")

    override_ffmpeg = _touch_exec(tmp_path / "override_bin" / "ffmpeg")
    override_ffprobe = _touch_exec(tmp_path / "override_bin" / "ffprobe")
    sys_ffmpeg = _touch_exec(tmp_path / "sys_bin" / "ffmpeg")
    sys_ffprobe = _touch_exec(tmp_path / "sys_bin" / "ffprobe")

    monkeypatch.delenv("LIVE_CUT_FFMPEG_PATH", raising=False)
    monkeypatch.delenv("LIVE_CUT_FFPROBE_PATH", raising=False)
    monkeypatch.setenv("LIVE_CUT_BUNDLED_BIN_DIR", str(bundled))

    assert bundled_bin_dir() == bundled.resolve()
    # Bundled takes precedence over system PATH (which)
    assert (
        detect_ffmpeg(system_name="Darwin", which=lambda _: str(sys_ffmpeg)) == b_ffmpeg.resolve()
    )
    assert (
        detect_ffprobe(system_name="Darwin", which=lambda _: str(sys_ffprobe))
        == b_ffprobe.resolve()
    )

    # Explicit env override still takes highest precedence over bundled
    monkeypatch.setenv("LIVE_CUT_FFMPEG_PATH", str(override_ffmpeg))
    monkeypatch.setenv("LIVE_CUT_FFPROBE_PATH", str(override_ffprobe))
    assert detect_ffmpeg(system_name="Darwin", which=lambda _: str(sys_ffmpeg)) == override_ffmpeg
    assert (
        detect_ffprobe(system_name="Darwin", which=lambda _: str(sys_ffprobe)) == override_ffprobe
    )


def test_frozen_bundle_paths_detection(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("LIVE_CUT_BUNDLED_BIN_DIR", raising=False)
    monkeypatch.delenv("LIVE_CUT_FRONTEND_DIST", raising=False)

    meipass = tmp_path / "meipass"
    (meipass / "bin").mkdir(parents=True)
    (meipass / "frontend_dist").mkdir(parents=True)
    (meipass / "frontend_dist" / "index.html").write_text("<html>ok</html>", encoding="utf-8")

    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(meipass), raising=False)

    assert bundled_bin_dir() == (meipass / "bin").resolve()
    assert bundled_frontend_dist_dir() == (meipass / "frontend_dist").resolve()

    # Without index.html, bundled_frontend_dist_dir returns None
    (meipass / "frontend_dist" / "index.html").unlink()
    assert bundled_frontend_dist_dir() is None


def test_ensure_data_dirs_creates_browsers_dir(tmp_path: Path) -> None:
    ensure_data_dirs(tmp_path)
    assert browsers_dir(tmp_path).is_dir()


# --- 2. Three-tier browser detection priority (Chrome > Edge > Bundled Chromium) ---


def test_detect_browser_three_tier_priority(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("LIVE_CUT_CHROME_PATH", raising=False)

    chrome_bin = _touch_exec(tmp_path / "apps" / "Google Chrome")
    edge_bin = _touch_exec(tmp_path / "apps" / "Microsoft Edge")
    chromium_old = _create_fake_chromium(tmp_path, rev="1150", legacy_app=True)
    chromium_new = _create_fake_chromium(tmp_path, rev="1208", legacy_app=False)

    # All three exist -> Google Chrome wins
    d1 = detect_browser(
        tmp_path,
        system_name="Darwin",
        which=lambda _: None,
        chrome_candidates=[chrome_bin],
        edge_candidates=[edge_bin],
    )
    assert d1 is not None
    assert d1.kind == "chrome"
    assert d1.channel == "chrome"
    assert d1.path == chrome_bin.resolve()

    # No Chrome, Edge + Chromium exist -> Microsoft Edge wins
    d2 = detect_browser(
        tmp_path,
        system_name="Darwin",
        which=lambda _: None,
        chrome_candidates=[tmp_path / "missing_chrome"],
        edge_candidates=[edge_bin],
    )
    assert d2 is not None
    assert d2.kind == "msedge"
    assert d2.channel == "msedge"
    assert d2.path == edge_bin.resolve()

    # Only bundled Playwright Chromium exists -> latest revision wins, channel is None
    d3 = detect_browser(
        tmp_path,
        system_name="Darwin",
        which=lambda _: None,
        chrome_candidates=[tmp_path / "missing_chrome"],
        edge_candidates=[tmp_path / "missing_edge"],
    )
    assert d3 is not None
    assert d3.kind == "chromium"
    assert d3.channel is None
    assert d3.path == chromium_new.resolve()

    # Remove newer revision -> falls back to older Chromium.app
    chromium_new.unlink()
    d4 = detect_browser(
        tmp_path,
        system_name="Darwin",
        which=lambda _: None,
        chrome_candidates=[tmp_path / "missing_chrome"],
        edge_candidates=[tmp_path / "missing_edge"],
    )
    assert d4 is not None
    assert d4.kind == "chromium"
    assert d4.path == chromium_old.resolve()

    # Remove all -> returns None
    chromium_old.unlink()
    d5 = detect_browser(
        tmp_path,
        system_name="Darwin",
        which=lambda _: None,
        chrome_candidates=[tmp_path / "missing_chrome"],
        edge_candidates=[tmp_path / "missing_edge"],
    )
    assert d5 is None


# --- 3. DouyinAdapter integration with 3-tier browser detection ---


async def test_douyin_adapter_raises_clear_error_when_no_browser(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("app.services.adapters.douyin.detect_browser", lambda _root=None: None)
    adapter = DouyinAdapter(data_root=tmp_path)
    with pytest.raises(StreamDiscoveryError, match="未检测到可用浏览器"):
        await adapter._ensure_browser()


def test_build_chrome_launch_options_channel_and_executable_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("LIVE_CUT_CHROME_PATH", raising=False)

    edge_opts = build_chrome_launch_options(
        tmp_path / "profile",
        headless=True,
        channel="msedge",
        env={"HTTP_PROXY": "http://127.0.0.1:7890", "PATH": "/usr/bin"},
    )
    assert edge_opts["channel"] == "msedge"
    assert "executable_path" not in edge_opts
    assert "HTTP_PROXY" not in edge_opts["env"]

    chromium_path = tmp_path / "chromium"
    chromium_opts = build_chrome_launch_options(
        tmp_path / "profile",
        headless=True,
        channel=None,
        executable_path=chromium_path,
    )
    assert "channel" not in chromium_opts
    assert chromium_opts["executable_path"] == str(chromium_path)


# --- 4. BrowserInstaller progress, WS event, idempotency, and cancellation ---


def test_playwright_driver_cmd_and_percent_parser() -> None:
    cmd = resolve_playwright_driver_cmd()
    assert len(cmd) >= 3
    assert cmd[-2:] == ["install", "chromium"]

    assert extract_progress_percent("|■■■■      | 42% of 160.5 MiB") == 42.0
    assert extract_progress_percent("Downloading 99.5% done") == 99.5
    assert extract_progress_percent("no progress here") is None


async def test_browser_installer_progress_events_and_idempotency(tmp_path: Path) -> None:
    events = EventBus()
    install_calls = 0

    def detect_only_bundled(root: Path | None) -> DetectedBrowser | None:
        return detect_browser(
            root,
            system_name="Darwin",
            which=lambda _: None,
            chrome_candidates=[],
            edge_candidates=[],
        )

    async def fake_install(
        target_browsers_dir: Path,
        on_progress: ProgressCallback,
        cancel_event: asyncio.Event,
    ) -> None:
        nonlocal install_calls
        install_calls += 1
        assert target_browsers_dir == browsers_dir(tmp_path)
        on_progress(25.0, "正在下载内置 Chromium（25%）…")
        await asyncio.sleep(0.01)
        assert not cancel_event.is_set()
        on_progress(70.0, "正在下载内置 Chromium（70%）…")
        await asyncio.sleep(0.01)
        _create_fake_chromium(tmp_path, rev="1210")

    installer = BrowserInstaller(
        events=events,
        install_fn=fake_install,
        detect_browser_fn=detect_only_bundled,
    )

    initial = installer.get_status(tmp_path)
    assert initial.ready is False
    assert initial.install_state == "idle"
    assert initial.estimated_size_mb == 160

    received_frames: list[dict[str, Any]] = []
    async with events.subscribe() as queue:
        started = await installer.start_install(tmp_path)
        assert started.install_state == "installing"
        await installer.wait_idle(timeout_sec=3.0)
        while not queue.empty():
            frame = queue.get_nowait()
            if frame.type == "browser_install_updated":
                received_frames.append(frame.data)

    assert install_calls == 1
    percents = [float(f["percent"]) for f in received_frames]
    assert 25.0 in percents
    assert 70.0 in percents
    assert received_frames[-1]["install_state"] == "ready"
    assert received_frames[-1]["ready"] is True
    assert received_frames[-1]["browser_kind"] == "chromium"
    assert received_frames[-1]["percent"] == 100.0

    # Calling start_install again when browser is already ready is idempotent
    again = await installer.start_install(tmp_path)
    assert again.ready is True
    assert again.install_state == "ready"
    assert install_calls == 1


async def test_browser_installer_cancel(tmp_path: Path) -> None:
    events = EventBus()
    started_gate = asyncio.Event()
    cancelled_seen = False

    async def slow_install(
        _target_browsers_dir: Path,
        on_progress: ProgressCallback,
        cancel_event: asyncio.Event,
    ) -> None:
        nonlocal cancelled_seen
        on_progress(15.0, "正在下载内置 Chromium（15%）…")
        started_gate.set()
        try:
            await asyncio.wait_for(cancel_event.wait(), timeout=5.0)
            cancelled_seen = True
        except asyncio.CancelledError:
            cancelled_seen = True
            raise

    installer = BrowserInstaller(
        events=events,
        install_fn=slow_install,
        detect_browser_fn=lambda _root=None: None,
    )

    async with events.subscribe() as queue:
        st = await installer.start_install(tmp_path)
        assert st.install_state == "installing"
        await asyncio.wait_for(started_gate.wait(), timeout=2.0)

        cancelled = await installer.cancel_install(tmp_path)
        assert cancelled.install_state == "cancelled"
        assert cancelled.ready is False
        assert cancelled_seen is True

        frames = []
        while not queue.empty():
            fr = queue.get_nowait()
            if fr.type == "browser_install_updated":
                frames.append(fr.data)
        assert any(f["install_state"] == "cancelled" for f in frames)


# --- 5. Setup status / complete gate & params validation ---


def test_setup_status_and_complete_allows_missing_asr_models(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_browser = DetectedBrowser(
        kind="chromium",
        path=_create_fake_chromium(tmp_path),
        channel=None,
        display_name="内置 Chromium",
    )
    installer = BrowserInstaller(detect_browser_fn=lambda _root=None: fake_browser)

    async def fake_check_ffmpeg() -> FFmpegVersionInfo:
        return FFmpegVersionInfo(
            ok=True,
            path=tmp_path / "ffmpeg",
            version_raw="7.1",
            parsed_version=(7, 1),
            meets_minimum=True,
            message="FFmpeg 7.1 就绪",
        )

    monkeypatch.setattr("app.api.routes_setup.check_ffmpeg_version", fake_check_ffmpeg)
    monkeypatch.setattr("app.api.routes_setup.detect_ffprobe", lambda: tmp_path / "ffprobe")

    # Point ASR models to an empty dir so asr_models.ready is guaranteed False
    cfg = AppConfig(mode="real", data_root=tmp_path)
    app = create_app(config=cfg, browser_installer=installer)
    with TestClient(app) as client:
        empty_models = tmp_path / "empty_models"
        empty_models.mkdir()
        put_resp = client.put("/api/settings", json={"asr_models_dir": str(empty_models)})
        assert put_resp.status_code == 200

        st_resp = client.get("/api/setup/status")
        assert st_resp.status_code == 200
        st = st_resp.json()
        assert st["setup_completed"] is False
        assert st["asr_models"]["ready"] is False
        assert st["required_ready"] is True
        assert st["needs_setup"] is True
        assert st["browser"]["ready"] is True
        assert st["browser"]["browser_kind"] == "chromium"

        # Completing setup succeeds even though ASR models are not installed
        comp_resp = client.post("/api/setup/complete")
        assert comp_resp.status_code == 200
        comp = comp_resp.json()
        assert comp["setup_completed"] is True
        assert comp["required_ready"] is True
        assert comp["needs_setup"] is False

        # Subsequent GET reflects persisted setup_completed=True
        st_after = client.get("/api/setup/status").json()
        assert st_after["setup_completed"] is True
        assert st_after["needs_setup"] is False


def test_setup_complete_blocks_with_409_when_browser_or_ffmpeg_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Case A: Missing browser in real mode -> 409
    installer_no_browser = BrowserInstaller(detect_browser_fn=lambda _root=None: None)

    async def ok_ffmpeg() -> FFmpegVersionInfo:
        return FFmpegVersionInfo(
            ok=True,
            path=tmp_path / "ffmpeg",
            version_raw="7.1",
            parsed_version=(7, 1),
            meets_minimum=True,
            message="FFmpeg 7.1 就绪",
        )

    monkeypatch.setattr("app.api.routes_setup.check_ffmpeg_version", ok_ffmpeg)
    monkeypatch.setattr("app.api.routes_setup.detect_ffprobe", lambda: tmp_path / "ffprobe")

    app = create_app(
        config=AppConfig(mode="real", data_root=tmp_path),
        browser_installer=installer_no_browser,
    )
    with TestClient(app) as client:
        st = client.get("/api/setup/status").json()
        assert st["required_ready"] is False
        assert st["needs_setup"] is True

        blocked = client.post("/api/setup/complete")
        assert blocked.status_code == 409
        assert "浏览器" in blocked.json()["detail"]

    # Case B: Missing FFmpeg -> 409 even in sim mode
    async def missing_ffmpeg() -> FFmpegVersionInfo:
        return FFmpegVersionInfo(
            ok=False,
            path=None,
            version_raw=None,
            parsed_version=None,
            meets_minimum=False,
            message="未检测到 FFmpeg",
        )

    monkeypatch.setattr("app.api.routes_setup.check_ffmpeg_version", missing_ffmpeg)
    app_sim = create_app(
        config=AppConfig(mode="sim", data_root=tmp_path),
        browser_installer=installer_no_browser,
    )
    with TestClient(app_sim) as client:
        blocked2 = client.post("/api/setup/complete")
        assert blocked2.status_code == 409
        assert "FFmpeg" in blocked2.json()["detail"]


def test_setup_install_browser_route_and_ws_broadcast(tmp_path: Path) -> None:
    def detect_only_bundled(root: Path | None) -> DetectedBrowser | None:
        return detect_browser(
            root,
            system_name="Darwin",
            which=lambda _: None,
            chrome_candidates=[],
            edge_candidates=[],
        )

    async def quick_install(
        _target: Path,
        on_progress: ProgressCallback,
        _cancel: asyncio.Event,
    ) -> None:
        on_progress(50.0, "正在下载内置 Chromium（50%）…")
        await asyncio.sleep(0.02)
        _create_fake_chromium(tmp_path, rev="1222")

    installer = BrowserInstaller(
        install_fn=quick_install,
        detect_browser_fn=detect_only_bundled,
    )
    app = create_app(
        config=AppConfig(mode="sim", data_root=tmp_path),
        browser_installer=installer,
    )
    with TestClient(app) as client, client.websocket_connect("/ws/console") as ws:
        init = ws.receive_json()
        assert init["type"] == "init_snapshot"

        resp = client.post("/api/setup/install-browser")
        assert resp.status_code == 200
        assert resp.json()["install_state"] == "installing"

        seen_ready = False
        for _ in range(10):
            frame = ws.receive_json()
            if frame["type"] == "browser_install_updated" and frame["data"]["ready"]:
                seen_ready = True
                break
        assert seen_ready is True


async def test_params_repo_new_settings_and_env_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LIVE_CUT_UPDATE_REPO", "acme/live-stream-cut")
    db = DatabaseManager(data_root=tmp_path)
    conn = await db.connect()
    await db.migrate()
    try:
        defaults = await params_repo.get_all_params(conn, data_root=tmp_path)
        assert defaults["setup_completed"] is False
        assert defaults["update_repo"] == "acme/live-stream-cut"
        assert defaults["asr_provider"] == "local_qwen"

        updated = await params_repo.set_params(
            conn,
            {
                "setup_completed": True,
                "update_repo": "org-1/repo.2",
                "asr_provider": "cloud_api",
            },
            data_root=tmp_path,
        )
        assert updated["setup_completed"] is True
        assert updated["update_repo"] == "org-1/repo.2"
        assert updated["asr_provider"] == "cloud_api"

        with pytest.raises(ValueError, match="owner/repo"):
            await params_repo.set_params(conn, {"update_repo": "not-a-repo"}, data_root=tmp_path)
        with pytest.raises(ValueError, match="asr_provider"):
            await params_repo.set_params(conn, {"asr_provider": "unknown"}, data_root=tmp_path)
    finally:
        await db.close()


def test_open_external_rejects_unsafe_urls(tmp_path: Path) -> None:
    app = create_app(config=AppConfig(mode="sim", data_root=tmp_path))
    with TestClient(app) as client:
        for bad_url in (
            "http://example.com",
            "file:///etc/passwd",
            "javascript:alert(1)",
            "https://github.com/org/repo; rm -rf /",
            "https://github.com/org/repo\nwhoami",
            "-a Safari https://example.com",
        ):
            resp = client.post("/api/app/open-external", json={"url": bad_url})
            assert resp.status_code == 422, f"Expected 422 for {bad_url!r}, got {resp.status_code}"


# --- 6. SemVer parsing & GitHub Releases update checker ---


def test_parse_semver_and_dmg_selection() -> None:
    assert parse_semver("v1.2.3") == (1, 2, 3)
    assert parse_semver("1.2.3") == (1, 2, 3)
    assert parse_semver("V2.0") == (2, 0, 0)
    assert parse_semver("1.10.2-beta.1") == (1, 10, 2)
    assert parse_semver("v1.10.0") > parse_semver("v1.9.9")

    with pytest.raises(ValueError):
        parse_semver("not-a-version")

    assets = [
        {"name": "app-1.2.0-x64.dmg", "browser_download_url": "https://example.com/x64.dmg"},
        {"name": "app-1.2.0-arm64.dmg", "browser_download_url": "https://example.com/arm64.dmg"},
        {"name": "app-1.2.0-arm64.zip", "browser_download_url": "https://example.com/arm64.zip"},
    ]
    picked = select_macos_dmg_asset(assets)
    assert picked is not None
    assert picked["name"] == "app-1.2.0-arm64.dmg"

    fallback = select_macos_dmg_asset([assets[0], assets[2]])
    assert fallback is not None
    assert fallback["name"] == "app-1.2.0-x64.dmg"


async def test_check_github_release_scenarios() -> None:
    # 1. Unconfigured repo
    unconfigured = await check_github_release("", "1.0.0")
    assert unconfigured.configured is False
    assert unconfigured.has_update is False
    assert "尚未配置" in unconfigured.message

    # 2. Newer version available with arm64 .dmg asset
    captured_headers: dict[str, str] = {}

    async def fake_newer(
        url: str, headers: Mapping[str, str], _timeout: float
    ) -> HttpJsonResult:
        assert url == "https://api.github.com/repos/owner/app/releases/latest"
        captured_headers.update(headers)
        return HttpJsonResult(
            status_code=200,
            payload={
                "tag_name": "v1.2.0",
                "name": "v1.2.0 正式版",
                "body": "- 新增首次初始化向导",
                "html_url": "https://github.com/owner/app/releases/tag/v1.2.0",
                "published_at": "2026-12-14T00:00:00Z",
                "assets": [
                    {
                        "name": "live-stream-cut-1.2.0-x64.dmg",
                        "size": 1000,
                        "browser_download_url": "https://github.com/owner/app/releases/download/v1.2.0/x64.dmg",
                    },
                    {
                        "name": "live-stream-cut-1.2.0-arm64.dmg",
                        "size": 2048,
                        "browser_download_url": "https://github.com/owner/app/releases/download/v1.2.0/arm64.dmg",
                    },
                ],
            },
        )

    newer = await check_github_release("owner/app", "1.0.0", http_get=fake_newer)
    assert captured_headers["Accept"] == "application/vnd.github+json"
    assert captured_headers["User-Agent"] == "live-stream-cut/1.0.0"
    assert newer.configured is True
    assert newer.has_update is True
    assert newer.latest_version == "1.2.0"
    assert newer.asset_name == "live-stream-cut-1.2.0-arm64.dmg"
    assert newer.download_url == "https://github.com/owner/app/releases/download/v1.2.0/arm64.dmg"
    assert newer.asset_size_bytes == 2048
    assert newer.error is None

    # 3. Already up to date
    up_to_date = await check_github_release("owner/app", "1.2.0", http_get=fake_newer)
    assert up_to_date.configured is True
    assert up_to_date.has_update is False
    assert "最新" in up_to_date.message

    # 4. 404 (no releases published yet)
    async def fake_404(_u: str, _h: Mapping[str, str], _t: float) -> HttpJsonResult:
        return HttpJsonResult(status_code=404, payload={"message": "Not Found"})

    no_rel = await check_github_release("owner/app", "1.0.0", http_get=fake_404)
    assert no_rel.configured is True
    assert no_rel.has_update is False
    assert no_rel.error is None
    assert "尚未发布" in no_rel.message

    # 5. 403 rate limit / private repo
    async def fake_403(_u: str, _h: Mapping[str, str], _t: float) -> HttpJsonResult:
        return HttpJsonResult(status_code=403, payload={"message": "API rate limit exceeded"})

    forbidden = await check_github_release("owner/app", "1.0.0", http_get=fake_403)
    assert forbidden.configured is True
    assert forbidden.has_update is False
    assert forbidden.error == "forbidden_or_rate_limited"

    # 6. Network timeout fallback
    async def fake_timeout(_u: str, _h: Mapping[str, str], _t: float) -> HttpJsonResult:
        raise httpx.ReadTimeout("timed out")

    timed_out = await check_github_release("owner/app", "1.0.0", http_get=fake_timeout)
    assert timed_out.configured is True
    assert timed_out.has_update is False
    assert timed_out.error == "timeout"
    assert "超时" in timed_out.message


def test_app_check_update_endpoint_uses_query_or_saved_repo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen_repos: list[str] = []

    async def stub_check(repo: str, current_version: str) -> Any:
        seen_repos.append(repo)
        return await check_github_release(
            repo,
            current_version,
            http_get=lambda _u, _h, _t: asyncio.sleep(
                0, result=HttpJsonResult(status_code=404, payload={})
            ),
        )

    monkeypatch.setattr("app.api.routes_setup.check_github_release", stub_check)
    monkeypatch.delenv("LIVE_CUT_UPDATE_REPO", raising=False)

    app = create_app(config=AppConfig(mode="sim", data_root=tmp_path))
    with TestClient(app) as client:
        r1 = client.get("/api/app/check-update")
        assert r1.status_code == 200
        assert r1.json()["configured"] is False

        r2 = client.get("/api/app/check-update", params={"repo": "demo/project"})
        assert r2.status_code == 200
        assert r2.json()["repo"] == "demo/project"

        put = client.put("/api/settings", json={"update_repo": "saved/repo"})
        assert put.status_code == 200
        r3 = client.get("/api/app/check-update")
        assert r3.status_code == 200
        assert r3.json()["repo"] == "saved/repo"

    assert seen_repos == ["", "demo/project", "saved/repo"]


# --- 7. SPA static hosting mode ---


def test_spa_static_hosting_and_api_404_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dist_dir = tmp_path / "frontend_dist"
    assets_dir = dist_dir / "assets"
    assets_dir.mkdir(parents=True)
    (dist_dir / "index.html").write_text(
        "<!doctype html><html><body>SPA OK</body></html>", encoding="utf-8"
    )
    (assets_dir / "app.js").write_text("console.log('live-stream-cut');", encoding="utf-8")
    (dist_dir / "favicon.ico").write_bytes(b"ICO")

    monkeypatch.setenv("LIVE_CUT_FRONTEND_DIST", str(dist_dir))
    monkeypatch.delenv("LIVE_CUT_SERVE_FRONTEND", raising=False)

    app = create_app(config=AppConfig(mode="sim", data_root=tmp_path / "data"))
    with TestClient(app) as client:
        root = client.get("/")
        assert root.status_code == 200
        assert "SPA OK" in root.text

        subroute = client.get("/settings")
        assert subroute.status_code == 200
        assert "SPA OK" in subroute.text

        asset = client.get("/assets/app.js")
        assert asset.status_code == 200
        assert "live-stream-cut" in asset.text

        favicon = client.get("/favicon.ico")
        assert favicon.status_code == 200
        assert favicon.content == b"ICO"

        health = client.get("/api/health")
        assert health.status_code == 200
        assert health.json()["status"] == "ok"

        missing_api = client.get("/api/nonexistent")
        assert missing_api.status_code == 404

        missing_ws = client.get("/ws/nonexistent")
        assert missing_ws.status_code == 404

    # Explicit opt-out via LIVE_CUT_SERVE_FRONTEND=0
    monkeypatch.setenv("LIVE_CUT_SERVE_FRONTEND", "0")
    app_disabled = create_app(config=AppConfig(mode="sim", data_root=tmp_path / "data2"))
    with TestClient(app_disabled) as client:
        assert client.get("/").status_code == 404
        assert client.get("/api/health").status_code == 200
