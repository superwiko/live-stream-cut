"""Unit tests for LiveCut v0.1.1 two-phase macOS self-updater and UI window cleanup."""

from __future__ import annotations

import asyncio
import os
import shlex
import signal
import stat
import subprocess
import sys
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

import desktop_entry
from app.config import AppConfig
from app.core.events import EventBus
from app.main import create_app
from app.services.updater import (
    AppUpdater,
    DownloadProgressFn,
    HttpJsonResult,
    check_github_release,
    detect_updatable_app_bundle,
    render_apply_update_script,
    resolve_host_app_pid,
    validate_update_download_url,
)

TRUSTED_DMG_URL = (
    "https://github.com/superwiko/live-stream-cut/releases/download/v0.1.2/LiveCut-v0.1.2-arm64.dmg"
)


# ---------------------------------------------------------------------------
# 1. Updatable macOS .app bundle detection
# ---------------------------------------------------------------------------


def test_detect_updatable_app_bundle_scenarios(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Non-macOS
    bundle, can_update, reason = detect_updatable_app_bundle(system_name="Linux", frozen=True)
    assert bundle is None
    assert can_update is False
    assert reason is not None and "macOS" in reason

    # Dev mode (not frozen, no env override)
    monkeypatch.delenv("LIVE_CUT_SELF_UPDATE_TARGET_APP", raising=False)
    monkeypatch.setattr(sys, "frozen", False, raising=False)
    bundle, can_update, reason = detect_updatable_app_bundle(system_name="Darwin")
    assert bundle is None
    assert can_update is False
    assert reason is not None and "源码开发模式" in reason

    # Mounted DMG inside /Volumes/
    bundle, can_update, reason = detect_updatable_app_bundle(
        system_name="Darwin",
        frozen=True,
        executable="/Volumes/LiveCut/LiveCut.app/Contents/MacOS/LiveCut",
        env={},
    )
    assert bundle is not None
    assert bundle.name == "LiveCut.app"
    assert can_update is False
    assert reason is not None and "应用程序" in reason

    # Writable LiveCut.app via LIVE_CUT_SELF_UPDATE_TARGET_APP env override
    writable_app = tmp_path / "Applications" / "LiveCut.app"
    writable_app.mkdir(parents=True)
    bundle, can_update, reason = detect_updatable_app_bundle(
        system_name="Darwin",
        frozen=False,
        env={"LIVE_CUT_SELF_UPDATE_TARGET_APP": str(writable_app)},
    )
    assert bundle == writable_app.resolve()
    assert can_update is True
    assert reason is None

    # Read-only parent directory -> False
    ro_parent = tmp_path / "ReadOnlyApps"
    ro_app = ro_parent / "LiveCut.app"
    ro_app.mkdir(parents=True)
    ro_parent.chmod(stat.S_IRUSR | stat.S_IXUSR)
    try:
        # Root user ignores chmod read-only, so only assert if os.access actually sees non-writable
        if not os.access(ro_parent, os.W_OK):
            bundle, can_update, reason = detect_updatable_app_bundle(
                system_name="Darwin",
                frozen=False,
                env={"LIVE_CUT_SELF_UPDATE_TARGET_APP": str(ro_app)},
            )
            assert bundle == ro_app.resolve()
            assert can_update is False
            assert reason is not None and "不可写" in reason
    finally:
        ro_parent.chmod(stat.S_IRWXU)


async def test_check_github_release_populates_can_self_update(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app_bundle = tmp_path / "LiveCut.app"
    app_bundle.mkdir()
    monkeypatch.setenv("LIVE_CUT_SELF_UPDATE_TARGET_APP", str(app_bundle))

    async def fake_get(_url: str, _headers: Mapping[str, str], _timeout: float) -> HttpJsonResult:
        return HttpJsonResult(
            status_code=200,
            payload={
                "tag_name": "v0.1.2",
                "name": "v0.1.2",
                "assets": [
                    {
                        "name": "LiveCut-v0.1.2-arm64.dmg",
                        "size": 12345,
                        "browser_download_url": TRUSTED_DMG_URL,
                    }
                ],
            },
        )

    res = await check_github_release("superwiko/live-stream-cut", "0.1.1", http_get=fake_get)
    assert res.has_update is True
    assert res.can_self_update is True
    assert res.self_update_reason is None


# ---------------------------------------------------------------------------
# 2. Trusted download URL validation
# ---------------------------------------------------------------------------


def test_validate_update_download_url() -> None:
    valid_urls = (
        TRUSTED_DMG_URL,
        "https://objects.githubusercontent.com/github-production-release-asset-123/LiveCut.dmg",
        "https://release-assets.githubusercontent.com/assets/LiveCut-arm64.DMG",
        "https://uploads.github.com/releases/LiveCut.dmg",
        "https://sub.githubusercontent.com/path/App.dmg?token=abc",
    )
    for url in valid_urls:
        assert validate_update_download_url(url) == url

    invalid_urls = (
        "",
        "http://github.com/superwiko/live-stream-cut/releases/download/v0.1.2/LiveCut.dmg",
        "https://evil.com/LiveCut.dmg",
        "https://evilgithub.com/LiveCut.dmg",
        "https://github.com.evil.com/LiveCut.dmg",
        "https://user:pass@github.com/superwiko/live-stream-cut/LiveCut.dmg",
        "https://github.com/superwiko/live-stream-cut/releases/download/v0.1.2/LiveCut.zip",
        "https://github.com/superwiko/live-stream-cut/LiveCut.dmg;rm -rf /",
        "https://github.com/superwiko/live-stream-cut/Live Cut.dmg",
        "https://github.com/superwiko/live-stream-cut/LiveCut.dmg\n",
        "file:///Applications/LiveCut.dmg",
    )
    for bad in invalid_urls:
        with pytest.raises(ValueError):
            validate_update_download_url(bad)


# ---------------------------------------------------------------------------
# 3. Atomic shell script rendering + /bin/sh -n syntax check
# ---------------------------------------------------------------------------


def test_render_apply_update_script_quoting_and_syntax(tmp_path: Path) -> None:
    tricky_dir = tmp_path / "dir with spaces & $(echo pwn)"
    dmg_path = tricky_dir / "LiveCut-v0.1.2-arm64.dmg"
    target_app = tricky_dir / "LiveCut.app"
    log_file = tricky_dir / "logs" / "updater.log"
    script_file = tmp_path / "apply_update.sh"

    script = render_apply_update_script(
        pid=42424,
        dmg_path=dmg_path,
        target_app=target_app,
        log_file=log_file,
        script_path=script_file,
    )

    assert f"DMG_PATH={shlex.quote(str(dmg_path))}" in script
    assert f"TARGET_APP={shlex.quote(str(target_app))}" in script
    assert f"BACKUP_APP={shlex.quote(f'{target_app}.bak.42424')}" in script
    assert f"LOG_FILE={shlex.quote(str(log_file))}" in script
    assert 'ditto "$SRC_APP" "$TARGET_APP"' in script
    assert 'xattr -cr "$TARGET_APP"' in script
    assert "rollback_and_relaunch" in script
    assert 'mv "$TARGET_APP" "$BACKUP_APP"' in script
    assert 'mv "$BACKUP_APP" "$TARGET_APP"' in script
    assert 'hdiutil attach -nobrowse -readonly -mountpoint "$MOUNT_DIR" "$DMG_PATH"' in script
    assert 'hdiutil detach -force "$MOUNT_DIR"' in script
    assert 'open "$TARGET_APP"' in script
    assert 'kill -0 "$APP_PID"' in script

    script_file.write_text(script, encoding="utf-8")
    check = subprocess.run(["/bin/sh", "-n", str(script_file)], capture_output=True, text=True)
    assert check.returncode == 0, f"sh -n failed: {check.stderr}"


# ---------------------------------------------------------------------------
# 4. Two-phase API flow: install -> ready_to_restart, then apply -> restarting
# ---------------------------------------------------------------------------


def test_api_install_rejects_when_cannot_self_update_or_bad_url(tmp_path: Path) -> None:
    # Cannot self-update -> 409
    updater_disabled = AppUpdater(
        detect_bundle_fn=lambda: (None, False, "当前为源码开发模式，请使用正式安装的 LiveCut.app"),
    )
    app = create_app(
        config=AppConfig(mode="sim", data_root=tmp_path / "d1"),
        app_updater=updater_disabled,
    )
    with TestClient(app) as client:
        st = client.get("/api/app/update/status")
        assert st.status_code == 200
        assert st.json()["can_self_update"] is False
        assert st.json()["state"] == "idle"

        r_409 = client.post("/api/app/update/install", json={"download_url": TRUSTED_DMG_URL})
        assert r_409.status_code == 409
        assert "源码开发模式" in r_409.json()["detail"]

    # Can self-update, but untrusted URL -> 422
    fake_app = tmp_path / "LiveCut.app"
    fake_app.mkdir()
    updater_enabled = AppUpdater(detect_bundle_fn=lambda: (fake_app, True, None))
    app2 = create_app(
        config=AppConfig(mode="sim", data_root=tmp_path / "d2"),
        app_updater=updater_enabled,
    )
    with TestClient(app2) as client:
        r_422 = client.post(
            "/api/app/update/install",
            json={"download_url": "https://evil.example.com/LiveCut.dmg"},
        )
        assert r_422.status_code == 422


def test_api_two_phase_install_and_apply_with_recording_guard(tmp_path: Path) -> None:
    fake_app = tmp_path / "Apps" / "LiveCut.app"
    fake_app.mkdir(parents=True)

    verified_paths: list[Path] = []
    spawned_scripts: list[Path] = []
    quit_calls: list[bool] = []

    async def fake_download(
        _url: str,
        part_path: Path,
        on_progress: DownloadProgressFn,
        cancel_event: asyncio.Event,
    ) -> None:
        assert not cancel_event.is_set()
        part_path.parent.mkdir(parents=True, exist_ok=True)
        payload = b"FAKE-DMG-CONTENT" * 128
        part_path.write_bytes(payload[: len(payload) // 2])
        on_progress(len(payload) // 2, len(payload), 102400.0)
        await asyncio.sleep(0.01)
        part_path.write_bytes(payload)
        on_progress(len(payload), len(payload), 204800.0)

    async def fake_verify(dmg_path: Path, cancel_event: asyncio.Event) -> None:
        assert not cancel_event.is_set()
        assert dmg_path.is_file()
        verified_paths.append(dmg_path)
        await asyncio.sleep(0.01)

    def fake_spawn(script_path: Path) -> None:
        assert script_path.is_file()
        spawned_scripts.append(script_path)

    updater = AppUpdater(
        detect_bundle_fn=lambda: (fake_app, True, None),
        download_fn=fake_download,
        verify_fn=fake_verify,
        spawn_helper_fn=fake_spawn,
        restart_delay_sec=0.05,
        progress_emit_interval_sec=0.05,
    )
    app = create_app(
        config=AppConfig(mode="sim", data_root=tmp_path / "data"),
        app_updater=updater,
    )

    with TestClient(app) as client:
        # Wire mock quit hook on app.state (simulating desktop_entry.py)
        app.state.request_app_quit = lambda: quit_calls.append(True)

        # Calling /apply before Phase 1 download/verify -> 409
        r_early = client.post("/api/app/update/apply")
        assert r_early.status_code == 409

        # Phase 1: POST /api/app/update/install -> downloads & verifies, stops at ready_to_restart!
        r_install = client.post(
            "/api/app/update/install",
            json={
                "download_url": TRUSTED_DMG_URL,
                "target_version": "0.1.2",
                "asset_name": "LiveCut-v0.1.2-arm64.dmg",
            },
        )
        assert r_install.status_code == 200
        assert r_install.json()["state"] in ("downloading", "verifying", "ready_to_restart")

        # Poll status until Phase 1 reaches ready_to_restart
        deadline = time.monotonic() + 3.0
        status_payload: dict[str, Any] = {}
        while time.monotonic() < deadline:
            status_payload = client.get("/api/app/update/status").json()
            if status_payload["state"] == "ready_to_restart":
                break
            time.sleep(0.02)

        assert status_payload["state"] == "ready_to_restart"
        assert status_payload["percent"] == 100.0
        assert status_payload["target_version"] == "0.1.2"
        assert status_payload["asset_name"] == "LiveCut-v0.1.2-arm64.dmg"
        assert len(verified_paths) == 1
        assert verified_paths[0].is_file()
        # CRITICAL: Phase 1 MUST NOT spawn helper or force quit!
        assert spawned_scripts == []
        assert quit_calls == []

        # Phase 2 guard: while recording is active, /apply MUST return 409 and NOT spawn/quit!
        app.state.runtime._record_state = "recording"
        r_busy = client.post("/api/app/update/apply")
        assert r_busy.status_code == 409
        assert "录制或导出中" in r_busy.json()["detail"]
        assert spawned_scripts == []
        assert quit_calls == []

        # Phase 2 guard: while master export is active, /apply MUST also return 409!
        app.state.runtime._record_state = "stopped"
        app.state.runtime._master_exporting_sessions.add("sess_1")
        r_export_busy = client.post("/api/app/update/apply")
        assert r_export_busy.status_code == 409
        app.state.runtime._master_exporting_sessions.clear()

        # Phase 2: once idle, POST /api/app/update/apply spawns helper & triggers request_quit!
        r_apply = client.post("/api/app/update/apply")
        assert r_apply.status_code == 200
        apply_body = r_apply.json()
        assert apply_body["state"] == "restarting"
        assert "重启" in apply_body["message"]
        assert len(spawned_scripts) == 1
        assert spawned_scripts[0].name == "apply_update.sh"

        # Wait briefly for delayed quit callback to fire
        quit_deadline = time.monotonic() + 2.0
        while time.monotonic() < quit_deadline and not quit_calls:
            time.sleep(0.02)
        assert quit_calls == [True]


# ---------------------------------------------------------------------------
# 5. Cancellation and WS progress events
# ---------------------------------------------------------------------------


async def test_updater_cancel_deletes_part_file_and_emits_ws_events(tmp_path: Path) -> None:
    fake_app = tmp_path / "LiveCut.app"
    fake_app.mkdir()
    events = EventBus()
    started_gate = asyncio.Event()
    created_part: list[Path] = []

    async def slow_download(
        _url: str,
        part_path: Path,
        on_progress: DownloadProgressFn,
        cancel_event: asyncio.Event,
    ) -> None:
        part_path.parent.mkdir(parents=True, exist_ok=True)
        part_path.write_bytes(b"partial-bytes")
        created_part.append(part_path)
        on_progress(13, 1000, 130.0)
        started_gate.set()
        await asyncio.wait_for(cancel_event.wait(), timeout=5.0)

    updater = AppUpdater(
        events=events,
        detect_bundle_fn=lambda: (fake_app, True, None),
        download_fn=slow_download,
    )

    received: list[dict[str, Any]] = []
    async with events.subscribe() as queue:
        st = await updater.start_install(
            tmp_path / "data",
            download_url=TRUSTED_DMG_URL,
            target_version="0.1.2",
        )
        assert st.state == "downloading"
        await asyncio.wait_for(started_gate.wait(), timeout=2.0)
        assert len(created_part) == 1
        assert created_part[0].is_file()

        cancelled = await updater.cancel_install()
        assert cancelled.state == "cancelled"
        assert not created_part[0].exists()

        while not queue.empty():
            frame = queue.get_nowait()
            if frame.type == "app_update_progress":
                received.append(frame.data)

    states = [item["state"] for item in received]
    assert "downloading" in states
    assert states[-1] == "cancelled"


def test_api_cancel_endpoint_cancels_active_download(tmp_path: Path) -> None:
    fake_app = tmp_path / "LiveCut.app"
    fake_app.mkdir()
    part_holder: list[Path] = []

    async def hanging_download(
        _url: str,
        part_path: Path,
        on_progress: DownloadProgressFn,
        cancel_event: asyncio.Event,
    ) -> None:
        part_path.parent.mkdir(parents=True, exist_ok=True)
        part_path.write_bytes(b"in-progress")
        part_holder.append(part_path)
        on_progress(11, 100, 100.0)
        await cancel_event.wait()

    updater = AppUpdater(
        detect_bundle_fn=lambda: (fake_app, True, None),
        download_fn=hanging_download,
    )
    app = create_app(
        config=AppConfig(mode="sim", data_root=tmp_path / "data"),
        app_updater=updater,
    )
    with TestClient(app) as client:
        r_start = client.post("/api/app/update/install", json={"download_url": TRUSTED_DMG_URL})
        assert r_start.status_code == 200
        assert r_start.json()["state"] == "downloading"

        # Allow download task to create the .part file
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and not part_holder:
            time.sleep(0.01)

        r_cancel = client.post("/api/app/update/cancel")
        assert r_cancel.status_code == 200
        assert r_cancel.json()["state"] == "cancelled"
        if part_holder:
            assert not part_holder[0].exists()


# ---------------------------------------------------------------------------
# 6. Desktop entry UI window cleanup & version bump check
# ---------------------------------------------------------------------------


def test_close_ui_windows_targets_only_dedicated_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    profile_dir = desktop_entry.ui_window_profile_dir(tmp_path)
    profile_dir.mkdir(parents=True)

    terminated_proc = False

    class FakeProc:
        def poll(self) -> int | None:
            return None

        def terminate(self) -> None:
            nonlocal terminated_proc
            terminated_proc = True

        def wait(self, timeout: float | None = None) -> int:
            return 0

        def kill(self) -> None:
            pass

    chrome_bin = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
    pgrep_stdout = "\n".join(
        [
            f"55001 {chrome_bin} --app=http://127.0.0.1:8790 "
            f"--user-data-dir={profile_dir} --new-window",
            f"55002 {chrome_bin} --user-data-dir={profile_dir}-other",
            f"55003 {chrome_bin} "
            "--user-data-dir=/Users/me/Library/Application Support/Google/Chrome",
        ]
    )

    def fake_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        assert cmd[0] == "pgrep"
        return subprocess.CompletedProcess(cmd, returncode=0, stdout=pgrep_stdout, stderr="")

    killed: list[tuple[int, int]] = []

    def fake_kill(pid: int, sig: int) -> None:
        killed.append((pid, sig))

    monkeypatch.setattr("desktop_entry.subprocess.run", fake_run)
    monkeypatch.setattr("desktop_entry.os.kill", fake_kill)

    desktop_entry._close_ui_windows(profile_dir, FakeProc())  # type: ignore[arg-type]

    assert terminated_proc is True
    assert killed == [(55001, signal.SIGTERM)]


def test_app_version_bumped_to_0_2_1() -> None:
    assert AppConfig().app_version == "0.2.1"
    assert desktop_entry.BUNDLED_APP_VERSION == "0.2.1"


def test_macos_dock_reopen_hook_triggers_callback() -> None:
    import desktop_entry

    called: list[str] = []
    ok = desktop_entry._install_macos_reopen_hook(lambda: called.append("reopened"))
    assert ok is True
    import rumps.rumps as rumps_mod  # type: ignore[import-untyped]

    delegate = rumps_mod.NSApp.alloc().init()
    assert delegate.respondsToSelector_("applicationShouldHandleReopen:hasVisibleWindows:")
    assert delegate.applicationShouldHandleReopen_hasVisibleWindows_(None, False) is True
    assert called == ["reopened"]


def test_close_app_window_endpoint_invokes_hook(tmp_path: Path) -> None:
    closed: list[bool] = []
    app = create_app(config=AppConfig(mode="sim", data_root=tmp_path))
    app.state.close_ui_window = lambda: closed.append(True)
    with TestClient(app) as client:
        resp = client.post("/api/app/window/close")
        assert resp.status_code == 200
        assert resp.json() == {"ok": True}
    assert closed == [True]


def test_detect_desktop_app_browser_falls_back_to_bundled_chromium(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("LIVE_CUT_CHROME_PATH", raising=False)
    monkeypatch.setattr("desktop_entry.shutil.which", lambda _name: None)

    bundled_bin = tmp_path / "browsers" / "chromium-1200" / "chrome-linux" / "chrome"
    bundled_bin.parent.mkdir(parents=True)
    bundled_bin.write_bytes(b"#!/bin/sh\n")

    # Without data_root -> None on Linux when no system Chrome/Edge found
    assert desktop_entry.detect_desktop_app_browser(system_name="Linux") is None
    # With data_root -> picks bundled Chromium before Safari/default browser fallback
    found = desktop_entry.detect_desktop_app_browser(data_root=tmp_path, system_name="Linux")
    assert found == bundled_bin.resolve()


def test_menubar_status_sync_and_quit_confirmation_while_recording() -> None:
    class FakeSnap:
        def __init__(self, elapsed_ms: int, room_title: str) -> None:
            self.elapsed_ms = elapsed_ms
            self.room_title = room_title
            self.room_id = "room_1"

    class FakeRuntime:
        def __init__(self, record_state: str, elapsed_ms: int, room_title: str) -> None:
            self.record_state = record_state
            self._snap = FakeSnap(elapsed_ms, room_title)

        def snapshot(self) -> FakeSnap:
            return self._snap

    class FakeApp:
        def __init__(self, runtime: FakeRuntime) -> None:
            self.state = type("State", (), {"runtime": runtime})()

    class FakeMenubarApp:
        title = "LiveCut"

    class FakeMenuItem:
        title = "空闲 · 未在录制"

    bar = FakeMenubarApp()
    item = FakeMenuItem()

    rec_app = FakeApp(FakeRuntime("recording", 3_723_000, "新品发布会"))
    desktop_entry._sync_menubar_status(bar, item, rec_app)
    assert bar.title == "LiveCut ● 01:02:03"
    assert item.title == "● 正在录制：新品发布会"

    idle_app = FakeApp(FakeRuntime("stopped", 0, ""))
    desktop_entry._sync_menubar_status(bar, item, idle_app)
    assert bar.title == "LiveCut"
    assert item.title == "空闲 · 未在录制"

    # Quit confirmation while recording: cancel (0) aborts, OK (1) proceeds
    prompts: list[dict[str, Any]] = []

    def fake_alert_cancel(**kwargs: Any) -> int:
        prompts.append(kwargs)
        return 0

    def fake_alert_ok(**kwargs: Any) -> int:
        prompts.append(kwargs)
        return 1

    assert desktop_entry._confirm_quit_if_recording(rec_app, fake_alert_cancel) is False
    assert len(prompts) == 1
    assert "新品发布会" in prompts[0]["message"]
    assert desktop_entry._confirm_quit_if_recording(rec_app, fake_alert_ok) is True
    # Idle -> proceeds immediately without prompting
    assert desktop_entry._confirm_quit_if_recording(idle_app, fake_alert_cancel) is True
    assert len(prompts) == 2


async def test_updater_skips_intermediate_versions_and_prunes_obsolete_packages(
    tmp_path: Path,
) -> None:
    import tarfile

    from app.schemas.models import UpdateCheckResponse
    from app.services.updater import AppUpdater, compute_file_sha256

    fake_app = tmp_path / "LiveCut.app"
    fake_app.mkdir()

    def _build_patch(dest: Path) -> str:
        with tarfile.open(dest, "w:gz") as tf:
            for rel, content in (
                ("backend/app/__init__.py", b"# patch\n"),
                ("frontend_dist/index.html", b"<html>ok</html>"),
            ):
                src = tmp_path / f"_src_{dest.name}_{rel.replace('/', '_')}"
                src.write_bytes(content)
                tf.add(src, arcname=rel)
        return compute_file_sha256(dest)

    src_014 = tmp_path / "src_014.tar.gz"
    sha_014 = _build_patch(src_014)
    src_017 = tmp_path / "src_017.tar.gz"
    sha_017 = _build_patch(src_017)

    # Pre-seed an obsolete intermediate .dmg and leftover .part file in updates/
    updates_dir = tmp_path / "updates"
    updates_dir.mkdir(parents=True)
    stale_dmg = updates_dir / "LiveCut-v0.1.5-arm64.dmg"
    stale_dmg.write_bytes(b"old-dmg")
    stale_part = updates_dir / "LiveCut-v0.1.6-patch.tar.gz.part"
    stale_part.write_bytes(b"old-part")

    async def fake_download(
        url: str,
        dest: Path,
        on_progress: Any,
        _cancel: asyncio.Event,
    ) -> None:
        src = src_017 if "0.1.7" in url else src_014
        data = src.read_bytes()
        dest.write_bytes(data)
        on_progress(len(data), len(data), 1_000_000.0)

    updater = AppUpdater(
        detect_bundle_fn=lambda: (fake_app, True, None),
        download_fn=fake_download,
        probe_candidates_fn=lambda cands: asyncio.sleep(0, result=cands[:1]),
    )

    # 1. Download v0.1.4 first (user defers restart)
    await updater.start_install(
        tmp_path,
        download_url="https://github.com/superwiko/live-stream-cut/releases/download/v0.1.4/LiveCut-v0.1.4-patch.tar.gz",
        target_version="0.1.4",
        asset_name="LiveCut-v0.1.4-patch.tar.gz",
        update_kind="patch",
        expected_sha256=sha_014,
    )
    await updater.wait_idle(timeout_sec=5.0)
    assert updater.get_status().state == "ready_to_restart"
    assert sorted(p.name for p in updates_dir.iterdir()) == ["LiveCut-v0.1.4-patch.tar.gz"]

    # 2. User missed v0.1.5 & v0.1.6; newer check reports v0.1.7 -> supersedes staged v0.1.4
    check_017 = UpdateCheckResponse(
        configured=True,
        repo="superwiko/live-stream-cut",
        current_version="0.1.3",
        latest_version="0.1.7",
        has_update=True,
        can_self_update=True,
        update_kind="patch",
        patch_url="https://github.com/superwiko/live-stream-cut/releases/download/v0.1.7/LiveCut-v0.1.7-patch.tar.gz",
        patch_asset_name="LiveCut-v0.1.7-patch.tar.gz",
        patch_sha256=sha_017,
    )
    superseded_status = updater.set_latest_check(check_017)
    assert superseded_status.state == "idle"
    assert not (updates_dir / "LiveCut-v0.1.4-patch.tar.gz").exists()

    # 3. Downloading v0.1.7 leaves ONLY v0.1.7 in updates/
    await updater.start_install(
        tmp_path,
        download_url=check_017.patch_url or "",
        target_version="0.1.7",
        asset_name="LiveCut-v0.1.7-patch.tar.gz",
        update_kind="patch",
        expected_sha256=sha_017,
    )
    await updater.wait_idle(timeout_sec=5.0)
    assert updater.get_status().state == "ready_to_restart"
    assert updater.get_status().target_version == "0.1.7"
    assert sorted(p.name for p in updates_dir.iterdir()) == ["LiveCut-v0.1.7-patch.tar.gz"]


def test_overlay_pruning_keeps_only_latest_after_healthy_boot(tmp_path: Path) -> None:
    import overlay_bootstrap

    overlay_root = tmp_path / "overlay"
    for ver in ("0.1.4", "0.1.5", "0.1.6", "0.1.7"):
        d = overlay_root / f"v{ver}"
        (d / "backend" / "app").mkdir(parents=True)
        (d / "backend" / "app" / "__init__.py").write_text("", encoding="utf-8")
        (d / "frontend_dist").mkdir(parents=True)
        (d / "frontend_dist" / "index.html").write_text("ok", encoding="utf-8")

    # Stage 0.1.6 as healthy first, then stage 0.1.7 skipping 0.1.4 & 0.1.5
    overlay_bootstrap.stage_overlay_activation(
        tmp_path, version="0.1.6", overlay_dir=overlay_root / "v0.1.6"
    )
    overlay_bootstrap.mark_overlay_healthy(tmp_path)
    # After 0.1.6 is healthy, obsolete 0.1.4 & 0.1.5 are pruned (only 0.1.6 & newly staged exist)
    assert (overlay_root / "v0.1.6").is_dir()
    assert not (overlay_root / "v0.1.4").exists()
    assert not (overlay_root / "v0.1.5").exists()

    # Recreate v0.1.7 and stage it -> keeps v0.1.7 + rollback v0.1.6 during canary boot
    d7 = overlay_root / "v0.1.7"
    (d7 / "backend" / "app").mkdir(parents=True, exist_ok=True)
    (d7 / "backend" / "app" / "__init__.py").write_text("", encoding="utf-8")
    (d7 / "frontend_dist").mkdir(parents=True, exist_ok=True)
    (d7 / "frontend_dist" / "index.html").write_text("ok", encoding="utf-8")
    overlay_bootstrap.stage_overlay_activation(tmp_path, version="0.1.7", overlay_dir=d7)
    assert sorted(p.name for p in overlay_root.iterdir() if p.is_dir()) == ["v0.1.6", "v0.1.7"]

    # Once v0.1.7 boots healthy, rollback v0.1.6 is also pruned -> ONLY v0.1.7 remains
    overlay_bootstrap.mark_overlay_healthy(tmp_path)
    assert sorted(p.name for p in overlay_root.iterdir() if p.is_dir()) == ["v0.1.7"]


# ---------------------------------------------------------------------------
# 7. Electron sidecar LIVE_CUT_HOST_PID support & PyInstaller onedir discovery
# ---------------------------------------------------------------------------


async def test_resolve_host_app_pid_and_apply_update_targets_host_pid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import tarfile

    from app.services.updater import compute_file_sha256

    self_pid = os.getpid()
    assert resolve_host_app_pid({}) == self_pid
    assert resolve_host_app_pid({"LIVE_CUT_HOST_PID": ""}) == self_pid
    assert resolve_host_app_pid({"LIVE_CUT_HOST_PID": "0"}) == self_pid
    assert resolve_host_app_pid({"LIVE_CUT_HOST_PID": "1"}) == self_pid
    assert resolve_host_app_pid({"LIVE_CUT_HOST_PID": "-99"}) == self_pid
    assert resolve_host_app_pid({"LIVE_CUT_HOST_PID": "abc"}) == self_pid
    assert resolve_host_app_pid({"LIVE_CUT_HOST_PID": "²"}) == self_pid
    assert resolve_host_app_pid({"LIVE_CUT_HOST_PID": " 54321 "}) == 54321

    # Verify apply_update passes LIVE_CUT_HOST_PID to both DMG & patch helper scripts
    # and _trigger_delayed_quit(None) signals host_pid with SIGTERM.
    fake_host_pid = 54321 if self_pid != 54321 else 54322
    monkeypatch.setenv("LIVE_CUT_HOST_PID", str(fake_host_pid))

    fake_app = tmp_path / "Applications" / "LiveCut.app"
    fake_app.mkdir(parents=True)

    # Case A: DMG apply_update + delayed quit signaling host_pid
    dmg_scripts: list[Path] = []
    killed: list[tuple[int, int]] = []
    monkeypatch.setattr("app.services.updater.os.kill", lambda pid, sig: killed.append((pid, sig)))

    async def fake_dmg_download(
        _url: str, part_path: Path, on_progress: DownloadProgressFn, _cancel: asyncio.Event
    ) -> None:
        part_path.parent.mkdir(parents=True, exist_ok=True)
        part_path.write_bytes(b"FAKE-DMG")
        on_progress(8, 8, 1000.0)

    async def fake_dmg_verify(_dmg: Path, _cancel: asyncio.Event) -> None:
        return None

    dmg_updater = AppUpdater(
        detect_bundle_fn=lambda: (fake_app, True, None),
        download_fn=fake_dmg_download,
        verify_fn=fake_dmg_verify,
        spawn_helper_fn=lambda p: dmg_scripts.append(p),
        restart_delay_sec=0.01,
    )
    dmg_root = tmp_path / "dmg-data"
    await dmg_updater.start_install(
        dmg_root,
        download_url=TRUSTED_DMG_URL,
        target_version="0.2.1",
        asset_name="LiveCut-v0.2.1-arm64.dmg",
    )
    await dmg_updater.wait_idle(timeout_sec=5.0)
    await dmg_updater.apply_update(dmg_root, request_quit=None)

    assert len(dmg_scripts) == 1
    assert f"APP_PID={fake_host_pid}" in dmg_scripts[0].read_text(encoding="utf-8")

    await asyncio.sleep(0.05)
    assert killed == [(fake_host_pid, signal.SIGTERM)]

    # Case B: Patch apply_update also waits on LIVE_CUT_HOST_PID
    patch_root = tmp_path / "patch-data"
    staged_patch = patch_root / "updates" / "LiveCut-v0.2.1-patch.tar.gz"
    staged_patch.parent.mkdir(parents=True)
    with tarfile.open(staged_patch, "w:gz") as tf:
        for rel, content in (
            ("backend/app/__init__.py", b"# patch\n"),
            ("frontend_dist/index.html", b"<html>ok</html>"),
        ):
            src = tmp_path / f"_src_{rel.replace('/', '_')}"
            src.write_bytes(content)
            tf.add(src, arcname=rel)
    patch_sha = compute_file_sha256(staged_patch)

    patch_scripts: list[Path] = []
    patch_updater = AppUpdater(
        detect_bundle_fn=lambda: (fake_app, True, None),
        spawn_helper_fn=lambda p: patch_scripts.append(p),
        restart_delay_sec=0.01,
    )
    await patch_updater.start_install(
        patch_root,
        download_url="https://github.com/superwiko/live-stream-cut/releases/download/v0.2.1/LiveCut-v0.2.1-patch.tar.gz",
        target_version="0.2.1",
        asset_name="LiveCut-v0.2.1-patch.tar.gz",
        update_kind="patch",
        expected_sha256=patch_sha,
    )
    await patch_updater.wait_idle(timeout_sec=5.0)
    await patch_updater.apply_update(patch_root, request_quit=lambda: None)
    assert len(patch_scripts) == 1
    assert f"APP_PID={fake_host_pid}" in patch_scripts[0].read_text(encoding="utf-8")

    # Case C: Without LIVE_CUT_HOST_PID, _trigger_delayed_quit(None) signals os.getpid()
    killed.clear()
    monkeypatch.delenv("LIVE_CUT_HOST_PID", raising=False)
    await dmg_updater._trigger_delayed_quit(None)
    assert killed == [(self_pid, signal.SIGTERM)]


def test_headless_request_quit_signals_host_pid_and_onedir_env_discovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading

    # 1. PyInstaller 6 onedir layout: Resources/backend/LiveCutBackend + _internal/
    backend_dir = tmp_path / "LiveCut.app" / "Contents" / "Resources" / "backend"
    internal_dir = backend_dir / "_internal"
    (internal_dir / "frontend_dist").mkdir(parents=True)
    (internal_dir / "frontend_dist" / "index.html").write_text("<html>ok</html>", encoding="utf-8")
    (internal_dir / "bin").mkdir(parents=True)
    (internal_dir / "bin" / "ffmpeg").write_bytes(b"#!/bin/sh\n")
    fake_exe = backend_dir / "LiveCutBackend"
    fake_exe.write_bytes(b"")

    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(fake_exe))
    monkeypatch.setattr(sys, "_MEIPASS", str(internal_dir), raising=False)
    # Set to empty string via monkeypatch so pytest restores/deletes keys after test teardown
    monkeypatch.setenv("LIVE_CUT_FRONTEND_DIST", "")
    monkeypatch.setenv("LIVE_CUT_BUNDLED_BIN_DIR", "")
    monkeypatch.setenv("LIVE_CUT_MODE", "real")
    monkeypatch.setenv("LIVE_CUT_HOST", "127.0.0.1")
    monkeypatch.setenv("LIVE_CUT_PORT", "8790")

    desktop_entry.configure_runtime_env()
    assert os.environ["LIVE_CUT_FRONTEND_DIST"] == str((internal_dir / "frontend_dist").resolve())
    assert os.environ["LIVE_CUT_BUNDLED_BIN_DIR"] == str((internal_dir / "bin").resolve())

    # Stale non-existent inherited paths (e.g. from older v0.1.x Frameworks/bin) must be replaced
    monkeypatch.setenv(
        "LIVE_CUT_FRONTEND_DIST",
        str(tmp_path / "deleted_overlay" / "frontend_dist"),
    )
    monkeypatch.setenv("LIVE_CUT_BUNDLED_BIN_DIR", str(tmp_path / "old_Frameworks" / "bin"))
    desktop_entry.configure_runtime_env()
    assert os.environ["LIVE_CUT_FRONTEND_DIST"] == str((internal_dir / "frontend_dist").resolve())
    assert os.environ["LIVE_CUT_BUNDLED_BIN_DIR"] == str((internal_dir / "bin").resolve())

    # 2. _run_headless registers request_app_quit which signals LIVE_CUT_HOST_PID and exits server
    fake_host_pid = 65432 if os.getpid() != 65432 else 65433
    monkeypatch.setenv("LIVE_CUT_HOST_PID", str(fake_host_pid))
    killed: list[tuple[int, int]] = []
    monkeypatch.setattr("desktop_entry.os.kill", lambda pid, sig: killed.append((pid, sig)))
    monkeypatch.setattr("desktop_entry.signal.signal", lambda _sig, _handler: None)

    class FakeServer:
        should_exit = False

    class FakeApp:
        def __init__(self) -> None:
            self.state = type("State", (), {})()

    server = FakeServer()
    fake_app = FakeApp()

    def _trigger_after_register() -> None:
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            fn = getattr(fake_app.state, "request_app_quit", None)
            if callable(fn):
                fn()
                return
            time.sleep(0.01)

    worker = threading.Thread(target=_trigger_after_register, daemon=True)
    worker.start()

    rc = desktop_entry._run_headless(server, worker, fastapi_app=fake_app, data_root=None)
    assert rc == 0
    assert server.should_exit is True
    assert killed == [(fake_host_pid, signal.SIGTERM)]


# ---------------------------------------------------------------------------
# 8. Bilingual ui_language setting persistence & validation
# ---------------------------------------------------------------------------


async def test_ui_language_setting_persistence_normalization_and_validation(tmp_path: Path) -> None:
    from app.db.database import DatabaseManager
    from app.repositories import params_repo

    # Direct repository normalization & validation
    db = DatabaseManager(data_root=tmp_path / "repo")
    await db.migrate()
    try:
        initial = await params_repo.get_all_params(db.conn, data_root=tmp_path / "repo")
        assert initial["ui_language"] == "auto"

        for raw_val, expected in (
            ("zh", "zh-CN"),
            ("zh-cn", "zh-CN"),
            ("zh-CN", "zh-CN"),
            ("en", "en-US"),
            ("en-us", "en-US"),
            ("en-US", "en-US"),
            ("auto", "auto"),
        ):
            updated = await params_repo.set_params(
                db.conn,
                {"ui_language": raw_val},
                data_root=tmp_path / "repo",
            )
            assert updated["ui_language"] == expected

        for bad_val in ("fr-FR", "", "ja", 123, None):
            with pytest.raises(ValueError, match="ui_language"):
                await params_repo.set_params(
                    db.conn,
                    {"ui_language": bad_val},
                    data_root=tmp_path / "repo",
                )
    finally:
        await db.close()

    # REST API PUT/GET /api/settings persistence & 422 rejection
    app = create_app(config=AppConfig(mode="sim", data_root=tmp_path / "api"))
    with TestClient(app) as client:
        r0 = client.get("/api/settings")
        assert r0.status_code == 200
        assert r0.json()["ui_language"] == "auto"

        for lang in ("en-US", "zh-CN", "auto"):
            r_put = client.put("/api/settings", json={"ui_language": lang})
            assert r_put.status_code == 200
            assert r_put.json()["ui_language"] == lang

            r_get = client.get("/api/settings")
            assert r_get.status_code == 200
            assert r_get.json()["ui_language"] == lang

        r_bad = client.put("/api/settings", json={"ui_language": "fr-FR"})
        assert r_bad.status_code == 422
